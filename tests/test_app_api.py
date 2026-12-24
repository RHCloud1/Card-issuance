"""客户端 App 购买接口（app/api.py）。"""

from __future__ import annotations

from unittest.mock import patch

from app import crypto
from app.db import get_db, utcnow
from app.main import import_cards

from tests.test_crypto import SHOP_ADDRESS, CryptoTestBase

USDT = "usdt_trc20"


class AppApiTests(CryptoTestBase):
    def buy(self, **changes):
        return self.client.post("/api/app/orders", data={
            "product_id": self.product, "contact": "Buyer@example.com",
            "query_password": "buyer-password", "payment_provider": USDT, **changes,
        })

    def order(self, **changes):
        response = self.buy(**changes)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()["data"]

    def look_up(self, order_no, token):
        return self.client.get(f"/api/app/orders/{order_no}", headers={"X-Order-Token": token})

    def listed(self):
        response = self.client.get("/api/app/products")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return {p["id"]: p for p in response.get_json()["data"]}

    def methods(self):
        return [m["code"] for m in self.listed()[self.product]["methods"]]

    def add_product(self, cards=1, **changes):
        with self.app.app_context():
            db, now = get_db(), utcnow()
            product = db.execute(
                """INSERT INTO products (category_id, name, price_cents, status, buy_limit, created_at, updated_at)
                   VALUES ((SELECT id FROM categories LIMIT 1), 'Other', 100, 'active', 1, ?, ?)""", (now, now),
            ).lastrowid
            if cards:
                import_cards(product, "\n".join(f"OTHER-{product}-{i}" for i in range(cards)))
        for column, value in changes.items():
            self.execute(f"UPDATE products SET {column} = ? WHERE id = ?", (value, product))
        return product

    # ------------------------------------------------------------ tests

    def test_price_and_currency_follow_the_admin(self):
        self.assertEqual(self.listed()[self.product]["price"], "￥12.34")
        self.execute(
            "UPDATE products SET price_cents = 350, currency = 'USDT', name = '礼品卡 25 元' WHERE id = ?",
            (self.product,),
        )
        product = self.listed()[self.product]
        self.assertEqual(
            (product["name"], product["price"], product["in_stock"]), ("礼品卡 25 元", "3.50 USDT", True)
        )
        self.assertEqual(product["methods"], [{"code": USDT, "name": "USDT · TRC20"}])

    def test_cny_products_need_a_channel_that_takes_cny(self):
        self.assertEqual(self.methods(), [USDT])  # 默认：人民币标价，按汇率收 USDT
        self.assertEqual(self.order()["amount"], "￥12.34")
        self.app.config["ALLOW_USDT_FOR_CNY"] = False
        self.assertEqual(self.methods(), [])
        self.assertEqual(self.buy().status_code, 400)

    def test_only_card_products_on_sale(self):
        empty = self.add_product(cards=0)
        group = self.add_product(delivery_type="telegram")
        hidden = self.add_product(status="inactive")
        products = self.listed()
        self.assertFalse(products[empty]["in_stock"])
        self.assertNotIn(group, products)
        self.assertNotIn(hidden, products)
        for product in (empty, group, hidden, 9999, "x", ""):
            response = self.buy(product_id=product)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.get_json()["status"], "fail")
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM orders")[0]["n"], 0)

    def test_order_until_the_code_is_delivered(self):
        created = self.order()
        stored = self.order_row(created["order_no"])
        self.assertEqual((created["status"], stored["contact"]), ("pending", "buyer@example.com"))
        self.assertNotIn("codes", created)
        self.assertTrue(0 < created["seconds_left"] <= self.app.config["ORDER_EXPIRE_MINUTES"] * 60)
        self.assertEqual(created["pay"], {
            "type": "usdt", "network": "TRC20", "network_name": crypto.network(crypto.PROVIDER_TYPE)["label"],
            "address": SHOP_ADDRESS, "amount": crypto.units_to_text(stored["crypto_amount"]),
        })
        with patch("app.api.crypto.request_background_scan") as scan:
            waiting = self.look_up(created["order_no"], created["token"]).get_json()["data"]
            scan.assert_called_once()
        self.assertEqual(waiting["status"], "pending")

        self.scan(self.transfer(stored["crypto_amount"]))
        done = self.look_up(created["order_no"].lower(), created["token"]).get_json()["data"]
        cards = self.rows("SELECT content FROM cards WHERE order_id = ?", (stored["id"],))
        self.assertEqual((done["status"], done["codes"]), ("fulfilled", [cards[0]["content"]]))
        self.assertNotIn("pay", done)

    def test_other_channels_open_a_page(self):
        self.app.config["ENABLE_MOCK_PAYMENTS"] = True
        self.execute("UPDATE payment_providers SET is_enabled = 1 WHERE code = 'mock'")
        created = self.order(payment_provider="mock")
        self.assertEqual(created["pay"]["type"], "page")
        self.assertTrue(created["pay"]["url"].endswith(f"/checkout/{created['order_no']}"))

    def test_codes_need_the_token_of_that_order(self):
        first, second = self.order(), self.order(contact="other@example.com")
        self.scan(self.transfer(self.order_row(first["order_no"])["crypto_amount"]))
        for token in ("", "nonsense", second["token"], first["token"][:-1]):
            response = self.look_up(first["order_no"], token)
            self.assertEqual(response.status_code, 404)
            self.assertNotIn("SECRET-", response.get_data(as_text=True))
        # 同一个浏览器打开网页订单页，仍然要取卡密码
        self.assertNotIn("SECRET-", self.client.get(f"/checkout/{first['order_no']}").get_data(as_text=True))

    def test_limits_are_the_same_as_on_the_website(self):
        self.assertEqual(self.buy(contact="not-an-email").status_code, 400)
        self.assertEqual(self.buy(query_password="123").status_code, 400)
        for _ in range(self.app.config["ORDER_MAX_PENDING_PER_CONTACT"]):
            self.order()
        refused = self.buy()
        self.assertEqual(refused.status_code, 400)
        self.assertIn("未支付", refused.get_json()["message"])

    def test_only_on_the_default_site(self):
        now = utcnow()
        self.execute(
            """INSERT INTO sites (name, domain, theme, kind, is_active, created_at, updated_at)
               VALUES ('Second', 'second.example.com', '', 'cards', 1, ?, ?)""", (now, now),
        )
        base = "http://second.example.com"
        self.assertEqual(self.client.get("/", base_url=base).status_code, 200)
        self.assertEqual(self.client.get("/api/app/products", base_url=base).status_code, 404)
        self.assertEqual(self.client.post("/api/app/orders", base_url=base, data={}).status_code, 404)
