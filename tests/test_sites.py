"""多前端：一个后台挂多个域名的店面，商品只属于一个站点；后台专用域名。"""

from __future__ import annotations

import os
from unittest.mock import patch

from app.db import get_db, utcnow
from app.main import create_app, import_cards
from app.sites import parse_guide_urls

from tests.test_commerce import FormTokens
from tests.test_crypto import CryptoTestBase

MAIN = "http://localhost"
JOIN = "https://join.test"


class SitesTests(CryptoTestBase):
    def setUp(self):
        super().setUp()
        self.admin = self.admin_client()
        response = self.admin.post("/test-admin/sites", data={
            "name": "入群站", "domain": "Join.Test", "theme": "nightfall", "kind": "telegram", "is_active": "1",
            "csrf_token": self.token(self.admin, "/test-admin/sites"),
        })
        self.assertEqual(response.status_code, 302)
        self.site_id = self.rows("SELECT id FROM sites WHERE domain = 'join.test'")[0]["id"]
        with self.app.app_context():
            db = get_db()
            now = utcnow()
            category = db.execute("SELECT id FROM categories LIMIT 1").fetchone()[0]
            self.site_product = db.execute(
                """INSERT INTO products (category_id, name, price_cents, currency, status, buy_limit, site_id,
                       created_at, updated_at)
                   VALUES (?, '入群站商品', 800, 'USDT', 'active', 1, ?, ?, ?)""",
                (category, self.site_id, now, now),
            ).lastrowid
            import_cards(self.site_product, "JOIN-1\nJOIN-2")

    # ------------------------------------------------------------ helpers

    def get(self, client, path, base):
        return client.get(path, base_url=base)

    def tok(self, client, path, base):
        return FormTokens(client.get(path, base_url=base).get_data(as_text=True)).token

    def order(self, client, product, base):
        return client.post("/orders", base_url=base, data={
            "product_id": str(product), "quantity": "1", "contact": "buyer@example.com",
            "query_password": "buyer-password", "payment_provider": "usdt_trc20",
            "csrf_token": self.tok(client, f"/buy/{product}", base),
        })

    # ------------------------------------------------------------ tests

    def test_storefront_shows_only_own_products_and_branding(self):
        join = self.get(self.client, "/", JOIN).get_data(as_text=True)
        self.assertIn("入群站商品", join)
        self.assertNotIn("USDT product", join)
        self.assertIn('data-site="nightfall"', join)
        self.assertIn("<title>商品 - 入群站", join)
        self.assertIn("自助入群", join)
        main = self.get(self.client, "/", MAIN).get_data(as_text=True)
        self.assertIn("USDT product", main)
        self.assertNotIn("入群站商品", main)
        self.assertNotIn("data-site=", main)
        # 别的站点的商品当作不存在
        self.assertEqual(self.get(self.client, f"/buy/{self.site_product}", MAIN).status_code, 404)
        self.assertEqual(self.get(self.client, f"/buy/{self.product}", JOIN).status_code, 404)

    def test_guide_link_is_per_site(self):
        self.assertNotIn("hero-guide", self.get(self.client, "/", MAIN).get_data(as_text=True))
        self.app.config["GUIDE_LINK_TEXT"] = "使用教程"
        self.app.config["GUIDE_LINK_URLS"] = parse_guide_urls("default=https://main.test/a?x=1, Bad=javascript:alert(1)")
        self.assertIn('href="https://main.test/a?x=1"', self.get(self.client, "/", MAIN).get_data(as_text=True))
        # 没有单独配网址的站点不显示，也不露出默认站点的网址
        join = self.get(self.client, "/", JOIN).get_data(as_text=True)
        self.assertNotIn("hero-guide", join)
        self.assertNotIn("main.test", join)
        self.app.config["GUIDE_LINK_URLS"] = parse_guide_urls("default=https://main.test/a,Join.Test=https://join.test/b")
        self.assertIn('href="https://join.test/b"', self.get(self.client, "/", JOIN).get_data(as_text=True))

    def test_orders_are_isolated_per_site(self):
        response = self.order(self.client, self.site_product, JOIN)
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        order_no = response.location.rsplit("/", 1)[1]
        self.assertEqual(self.order_row(order_no)["site_id"], self.site_id)
        self.assertEqual(self.get(self.client, f"/checkout/{order_no}", JOIN).status_code, 200)
        self.assertEqual(self.get(self.client, f"/checkout/{order_no}", MAIN).status_code, 404)
        self.assertEqual(self.get(self.client, f"/checkout/{order_no}/status", MAIN).status_code, 404)
        # 订单查询只查本站
        for base, found in ((MAIN, False), (JOIN, True)):
            other = self.app.test_client()
            page = other.post("/order-query", base_url=base, data={
                "order_no": order_no, "contact": "buyer@example.com", "query_password": "buyer-password",
                "csrf_token": self.tok(other, "/order-query", base),
            }).get_data(as_text=True)
            self.assertEqual(order_no in page and "没有找到匹配的订单" not in page, found, base)
        # 在入群站的域名上买默认站点的商品：拒绝
        self.order(self.app.test_client(), self.product, JOIN)
        self.assertEqual(self.rows("SELECT * FROM orders WHERE product_id = ?", (self.product,)), [])

    def test_payment_still_matches_across_sites(self):
        order_no = self.order(self.client, self.site_product, JOIN).location.rsplit("/", 1)[1]
        main_no = self.order(self.app.test_client(), self.product, MAIN).location.rsplit("/", 1)[1]
        amounts = {self.order_row(o)["crypto_amount"] for o in (order_no, main_no)}
        self.assertEqual(len(amounts), 2)  # 共用一套唯一金额
        self.scan(self.transfer(self.order_row(order_no)["crypto_amount"], tx="JOINPAY"))
        self.assertEqual(self.order_row(order_no)["status"], "fulfilled")
        self.assertEqual(self.order_row(main_no)["status"], "pending")

    def test_tickets_record_site(self):
        client = self.app.test_client()
        client.post("/tickets/new", base_url=JOIN, data={
            "contact": "buyer@example.com", "subject": "进不去群", "message": "链接打不开",
            "csrf_token": self.tok(client, "/tickets/new", JOIN),
        })
        self.assertEqual(self.rows("SELECT site_id FROM support_tickets")[0]["site_id"], self.site_id)
        self.assertIn("入群站", self.admin.get("/test-admin/tickets").get_data(as_text=True))

    def test_inactive_site_is_404_not_default(self):
        self.execute("UPDATE sites SET is_active = 0 WHERE id = ?", (self.site_id,))
        self.assertEqual(self.get(self.client, "/", JOIN).status_code, 404)
        self.assertEqual(self.get(self.client, "/order-query", JOIN).status_code, 404)
        self.assertEqual(self.get(self.client, "/", MAIN).status_code, 200)

    def test_admin_product_site_and_site_validation(self):
        page = self.admin.get("/test-admin/products").get_data(as_text=True)
        self.assertIn("入群站", page)
        self.admin.post(f"/test-admin/products/{self.product}/edit", data={
            "name": "USDT product", "price": "12.34", "currency": "CNY", "status": "active", "sort_order": "1",
            "buy_limit": "5", "delivery_type": "cards", "site_id": str(self.site_id),
            "csrf_token": self.token(self.admin, f"/test-admin/products/{self.product}/edit"),
        })
        self.assertEqual(self.rows("SELECT site_id FROM products WHERE id = ?", (self.product,))[0]["site_id"], self.site_id)
        for domain, message in (("https://x.test/a", "域名格式不对"), ("join.test", "已经被其他站点使用")):
            page = self.admin.post("/test-admin/sites", data={
                "name": "x", "domain": domain, "theme": "", "kind": "cards",
                "csrf_token": self.token(self.admin, "/test-admin/sites"),
            }, follow_redirects=True).get_data(as_text=True)
            self.assertIn(message, page)
        page = self.admin.post(f"/test-admin/sites/{self.site_id}/delete", data={
            "csrf_token": self.token(self.admin, "/test-admin/sites"),
        }, follow_redirects=True).get_data(as_text=True)
        self.assertIn("个商品属于这个站点", page)


class AdminHostTests(CryptoTestBase):
    def setUp(self):
        super().setUp()
        self.app.config["ADMIN_HOST"] = "admin.test"

    def test_admin_only_on_admin_host(self):
        client = self.app.test_client()
        self.assertEqual(client.get("/test-admin/login", base_url=MAIN).status_code, 404)
        self.assertEqual(client.get("/test-admin/login", base_url=JOIN).status_code, 404)
        self.assertEqual(client.get("/test-admin/login", base_url="https://admin.test").status_code, 200)
        # 后台域名上没有店面，也不会跳转暴露后台地址
        self.assertEqual(client.get("/", base_url="https://admin.test").status_code, 404)
        self.assertEqual(client.get("/order-query", base_url="https://admin.test").status_code, 404)
        icon = client.get("/favicon.ico", base_url="https://admin.test")
        self.assertEqual(icon.status_code, 200)
        icon.close()
        self.assertEqual(client.get("/", base_url=MAIN).status_code, 200)

    def test_admin_host_cannot_be_a_site(self):
        admin = self.app.test_client()
        admin.post("/test-admin/login", base_url="https://admin.test", data={
            "username": "operator@example.com", "password": "test-operator-password",
            "csrf_token": FormTokens(admin.get("/test-admin/login", base_url="https://admin.test").get_data(as_text=True)).token,
        })
        page = admin.post("/test-admin/sites", base_url="https://admin.test", data={
            "name": "x", "domain": "admin.test", "theme": "", "kind": "cards",
            "csrf_token": FormTokens(admin.get("/test-admin/sites", base_url="https://admin.test").get_data(as_text=True)).token,
        }, follow_redirects=True).get_data(as_text=True)
        self.assertIn("后台专用域名", page)


class GatewaySiteTests(CryptoTestBase):
    def test_gateway_only_on_default_site(self):
        with patch.dict(os.environ, {"EPAY_PID": "1001", "EPAY_KEY": "test-epay-key-0123456789abcdef"}):
            app = create_app()
        app.config.update(TESTING=True)
        with app.app_context():
            now = utcnow()
            get_db().execute(
                "INSERT INTO sites (name, domain, theme, kind, is_active, created_at, updated_at) VALUES ('入群站', 'join.test', '', 'cards', 1, ?, ?)",
                (now, now),
            )
        client = app.test_client()
        self.assertEqual(client.get("/submit.php?pid=1001", base_url=JOIN).status_code, 404)
        self.assertEqual(client.get("/submit.php?pid=1001", base_url=MAIN).status_code, 400)

    def test_admin_links_point_to_order_site(self):
        self.app.config["ADMIN_HOST"] = "admin.test"
        self.app.config["APP_BASE_URL"] = "https://main.test"
        with self.app.app_context():
            now = utcnow()
            db = get_db()
            site = db.execute(
                "INSERT INTO sites (name, domain, theme, kind, is_active, created_at, updated_at) VALUES ('入群站', 'join.test', '', 'cards', 1, ?, ?)",
                (now, now),
            ).lastrowid
            db.execute("UPDATE products SET site_id = ? WHERE id = ?", (site, self.product))
        client = self.app.test_client()
        client.post("/orders", base_url="https://join.test", data={
            "product_id": str(self.product), "quantity": "1", "contact": "buyer@example.com",
            "query_password": "buyer-password", "payment_provider": "usdt_trc20",
            "csrf_token": FormTokens(client.get(f"/buy/{self.product}", base_url="https://join.test").get_data(as_text=True)).token,
        })
        order_no = self.rows("SELECT order_no FROM orders")[0]["order_no"]
        admin = self.app.test_client()
        admin.post("/test-admin/login", base_url="https://admin.test", data={
            "username": "operator@example.com", "password": "test-operator-password",
            "csrf_token": FormTokens(admin.get("/test-admin/login", base_url="https://admin.test").get_data(as_text=True)).token,
        })
        page = admin.get("/test-admin/orders", base_url="https://admin.test").get_data(as_text=True)
        self.assertIn(f"https://join.test/checkout/{order_no}", page)
        self.assertIn('class="brand" href="/test-admin"', page)
