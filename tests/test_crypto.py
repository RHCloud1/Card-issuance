"""USDT-TRC20 收款：唯一金额、链上匹配、迟到/滞后付款与后台补单。

链上接口全部用假数据替换，不访问网络。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from app import crypto
from app.db import get_db, utcnow
from app.main import create_app, expire_stale_orders, import_cards

from tests.test_commerce import FormTokens

ROOT = Path(__file__).resolve().parents[1]
TEMP_ROOT = ROOT / ".review-artifacts" / "tmp"
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def tron_address(seed: bytes) -> str:
    payload = b"\x41" + hashlib.sha256(seed).digest()[:20]
    raw = payload + hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    number = int.from_bytes(raw, "big")
    out = ""
    while number:
        number, rem = divmod(number, 58)
        out = B58[rem] + out
    return out


SHOP_ADDRESS = tron_address(b"shop")
BUYER_ADDRESS = tron_address(b"buyer")


def iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


class CryptoTestBase(unittest.TestCase):
    def setUp(self):
        TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="crypto-", dir=TEMP_ROOT)
        self.addCleanup(self.temp.cleanup)
        env = {
            "DATABASE_PATH": str(Path(self.temp.name) / "shop.sqlite3"),
            "APP_SECRET": "isolated-crypto-test-secret",
            "ADMIN_USERNAME": "operator@example.com",
            "ADMIN_PASSWORD": "test-operator-password",
            "ADMIN_PATH": "/test-admin",
            "ENABLE_MOCK_PAYMENTS": "",
            "CRYPTO_WATCH_INTERVAL": "0",
        }
        self.environment = patch.dict(os.environ, env)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.app = create_app()
        self.app.config.update(TESTING=True)
        self.client = self.app.test_client()
        config = dict(crypto.DEFAULT_CONFIG, address=SHOP_ADDRESS, cny_per_usdt="7.20")
        self.execute(
            "UPDATE payment_providers SET is_enabled = 1, config_json = ? WHERE code = 'usdt_trc20'",
            (json.dumps(config),),
        )
        with self.app.app_context():
            db = get_db()
            now = utcnow()
            category = db.execute("SELECT id FROM categories LIMIT 1").fetchone()[0]
            self.product = db.execute(
                """INSERT INTO products (category_id, name, price_cents, status, buy_limit,
                       created_at, updated_at)
                   VALUES (?, 'USDT product', 1234, 'active', 5, ?, ?)""",
                (category, now, now),
            ).lastrowid
            import_cards(self.product, "\n".join(f"SECRET-{i}" for i in range(4)))

    # ------------------------------------------------------------ helpers

    def execute(self, sql, params=()):
        with self.app.app_context():
            get_db().execute(sql, params)

    def rows(self, sql, params=()):
        with self.app.app_context():
            return [dict(r) for r in get_db().execute(sql, params).fetchall()]

    def order_row(self, order_no):
        return self.rows("SELECT * FROM orders WHERE order_no = ?", (order_no,))[0]

    def token(self, client, page):
        return FormTokens(client.get(page).get_data(as_text=True)).token

    def post_order(self, client=None, quantity=1, provider="usdt_trc20"):
        client = client or self.client
        return client.post("/orders", data={
            "product_id": str(self.product),
            "quantity": str(quantity),
            "contact": "buyer@example.com",
            "query_password": "buyer-password",
            "payment_provider": provider,
            "csrf_token": self.token(client, f"/buy/{self.product}"),
        })

    def place_order(self, client=None, quantity=1):
        response = self.post_order(client, quantity)
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        return response.location.rsplit("/", 1)[1]

    def transfer(self, units, *, tx="TX1", when=None):
        return crypto.Transfer(tx, BUYER_ADDRESS, SHOP_ADDRESS, units, when or utcnow())

    def scan(self, *transfers):
        with self.app.app_context():
            provider = get_db().execute(
                "SELECT * FROM payment_providers WHERE code = 'usdt_trc20'"
            ).fetchone()
            return crypto.scan_provider(provider, fetch=lambda cfg, since: list(transfers))

    def admin_client(self):
        admin = self.app.test_client()
        admin.post("/test-admin/login", data={
            "username": "operator@example.com",
            "password": "test-operator-password",
            "csrf_token": self.token(admin, "/test-admin/login"),
        })
        return admin

    def backdate(self, order_no, *, created_ago, expires_ago):
        now = datetime.now(UTC)
        self.execute(
            "UPDATE orders SET created_at = ?, expires_at = ? WHERE order_no = ?",
            (iso(now - created_ago), iso(now - expires_ago), order_no),
        )


class CryptoPaymentTests(CryptoTestBase):

    def test_address_validation(self):
        self.assertTrue(crypto.is_valid_tron_address(crypto.MAINNET_USDT_CONTRACT))
        self.assertTrue(crypto.is_valid_tron_address(SHOP_ADDRESS))
        broken = SHOP_ADDRESS[:-1] + ("A" if SHOP_ADDRESS[-1] != "A" else "B")
        self.assertFalse(crypto.is_valid_tron_address(broken))
        self.assertFalse(crypto.is_valid_tron_address("0x" + "1" * 40))
        with self.assertRaises(crypto.CryptoConfigError):
            crypto.parse_config({"address": "", "cny_per_usdt": "7.2"})
        with self.assertRaises(crypto.CryptoConfigError):
            crypto.parse_config({"address": SHOP_ADDRESS, "cny_per_usdt": "0"})

    def test_cannot_enable_channel_without_valid_address(self):
        self.execute(
            "UPDATE payment_providers SET is_enabled = 0, config_json = '{}' WHERE code = 'usdt_trc20'"
        )
        admin = self.admin_client()
        admin.post("/test-admin/payments/usdt_trc20/toggle", data={
            "csrf_token": self.token(admin, "/test-admin/payments"),
        })
        enabled = self.rows("SELECT is_enabled FROM payment_providers WHERE code = 'usdt_trc20'")
        self.assertEqual(enabled[0]["is_enabled"], 0)

    def test_concurrent_orders_get_distinct_amounts(self):
        first = self.place_order()
        second = self.place_order()
        # 12.34 CNY / 7.20 = 1.7139 -> 向上取到 1.72，第二单加一个步长。
        self.assertEqual(self.order_row(first)["crypto_amount"], 1_720_000)
        self.assertEqual(self.order_row(second)["crypto_amount"], 1_730_000)
        self.assertEqual(self.order_row(first)["crypto_address"], SHOP_ADDRESS)
        page = self.client.get(f"/checkout/{first}").get_data(as_text=True)
        self.assertIn("1.72", page)
        self.assertIn(SHOP_ADDRESS, page)
        self.assertIn("<svg", page)

    def test_exact_transfer_fulfills_once(self):
        order_no = self.place_order()
        units = self.order_row(order_no)["crypto_amount"]
        self.scan(self.transfer(units))
        order = self.order_row(order_no)
        self.assertEqual(order["status"], "fulfilled")
        self.assertEqual(order["payment_trade_no"], "TX1")
        self.assertTrue(order["delivered_content"].startswith("SECRET-"))
        # 重复扫描不会重复发卡或重复记账
        self.scan(self.transfer(units))
        self.assertEqual(len(self.rows("SELECT * FROM payment_events")), 1)
        self.assertEqual(self.rows("SELECT status FROM crypto_transfers")[0]["status"], "matched")
        self.assertEqual(len(self.rows("SELECT * FROM cards WHERE status = 'sold'")), 1)

    def test_wrong_amount_stays_unmatched_until_admin_assigns(self):
        order_no = self.place_order()
        self.scan(self.transfer(1_700_000))
        self.assertEqual(self.order_row(order_no)["status"], "pending")
        transfer = self.rows("SELECT * FROM crypto_transfers")[0]
        self.assertEqual(transfer["status"], "unmatched")

        admin = self.admin_client()
        response = admin.post(f"/test-admin/crypto-transfers/{transfer['id']}/assign", data={
            "order_no": order_no,
            "csrf_token": self.token(admin, "/test-admin/crypto-transfers"),
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.order_row(order_no)["status"], "fulfilled")
        self.assertEqual(self.rows("SELECT status FROM crypto_transfers")[0]["status"], "matched")

    def test_one_transfer_cannot_pay_two_orders(self):
        first = self.place_order()
        second = self.place_order()
        self.scan(self.transfer(self.order_row(first)["crypto_amount"]))
        transfer = self.rows("SELECT * FROM crypto_transfers")[0]
        with self.app.app_context(), self.assertRaises(ValueError):
            crypto.assign_transfer("usdt_trc20", transfer["tx_id"], second, admin_override=True)
        self.assertEqual(self.order_row(second)["status"], "pending")

    def test_on_time_payment_seen_after_expiry_is_still_delivered(self):
        order_no = self.place_order()
        units = self.order_row(order_no)["crypto_amount"]
        self.backdate(order_no, created_ago=timedelta(minutes=20), expires_ago=timedelta(minutes=5))
        with self.app.app_context():
            expire_stale_orders()
        self.assertEqual(self.order_row(order_no)["status"], "expired")
        self.assertEqual(len(self.rows("SELECT * FROM cards WHERE status = 'reserved'")), 0)

        paid = iso(datetime.now(UTC) - timedelta(minutes=10))
        self.scan(self.transfer(units, when=paid))
        order = self.order_row(order_no)
        self.assertEqual(order["status"], "fulfilled")
        self.assertEqual(order["error_message"], "")

    def test_late_payment_is_recorded_not_delivered_then_admin_can_fulfil(self):
        order_no = self.place_order()
        units = self.order_row(order_no)["crypto_amount"]
        self.backdate(order_no, created_ago=timedelta(minutes=40), expires_ago=timedelta(minutes=25))
        with self.app.app_context():
            expire_stale_orders()
        self.scan(self.transfer(units, when=utcnow()))
        order = self.order_row(order_no)
        self.assertEqual(order["status"], "abnormal")
        self.assertEqual(order["delivered_content"], "")
        self.assertEqual(self.rows("SELECT status FROM crypto_transfers")[0]["status"], "late")

        admin = self.admin_client()
        admin.post(f"/test-admin/orders/{order_no}/confirm-paid", data={
            "reference": "TX1",
            "csrf_token": self.token(admin, "/test-admin/orders"),
        })
        self.assertEqual(self.order_row(order_no)["status"], "fulfilled")

    def test_slot_of_recently_expired_order_is_not_reused(self):
        first = self.place_order()
        self.backdate(first, created_ago=timedelta(minutes=20), expires_ago=timedelta(minutes=5))
        with self.app.app_context():
            expire_stale_orders()
        second = self.place_order()
        self.assertNotEqual(
            self.order_row(first)["crypto_amount"], self.order_row(second)["crypto_amount"]
        )

    def test_status_endpoint_scans_in_background_without_blocking(self):
        order_no = self.place_order()
        units = self.order_row(order_no)["crypto_amount"]
        release = threading.Event()

        def slow_fetch(cfg, since):
            release.wait(timeout=10)  # 模拟 TronGrid 慢响应
            return [self.transfer(units)]

        with patch.object(crypto, "fetch_transfers", side_effect=slow_fetch):
            response = self.client.get(f"/checkout/{order_no}/status")
            # 请求立即返回，不等链上查询
            self.assertEqual(response.get_json(), {"status": "pending"})
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            release.set()
            for _ in range(200):
                if not crypto._on_demand_lock.locked():
                    break
                time.sleep(0.02)
        self.assertEqual(self.client.get(f"/checkout/{order_no}/status").get_json(),
                         {"status": "fulfilled"})

    def test_amount_of_expired_order_is_reused_after_two_days(self):
        first = self.place_order()
        units = self.order_row(first)["crypto_amount"]
        # 过期 1 天：还在冷却，新订单拿下一个尾数
        self.backdate(first, created_ago=timedelta(days=1, minutes=15), expires_ago=timedelta(days=1))
        with self.app.app_context():
            expire_stale_orders()
        second = self.place_order()
        self.assertNotEqual(self.order_row(second)["crypto_amount"], units)
        # 过期超过 2 天：同一金额可以再用
        for order_no in (first, second):
            self.backdate(order_no, created_ago=timedelta(days=2, hours=1), expires_ago=timedelta(days=2, minutes=1))
        with self.app.app_context():
            expire_stale_orders()
        third = self.place_order()
        self.assertEqual(self.order_row(third)["crypto_amount"], units)

    def test_amount_of_paid_order_is_reused_after_one_day(self):
        first = self.place_order()
        units = self.order_row(first)["crypto_amount"]
        self.scan(self.transfer(units))
        self.assertEqual(self.order_row(first)["status"], "fulfilled")
        long_ago = iso(datetime.now(UTC) - timedelta(days=1, hours=1))
        self.execute("UPDATE orders SET created_at = ?, paid_at = ? WHERE order_no = ?", (long_ago, long_ago, first))
        second = self.place_order()
        self.assertEqual(self.order_row(second)["crypto_amount"], units)

    def test_late_payment_is_not_given_to_new_order_reusing_amount(self):
        old = self.place_order()
        units = self.order_row(old)["crypto_amount"]
        # 旧订单过期 3 小时（超过旧版 2 小时冷却）
        self.backdate(old, created_ago=timedelta(hours=3, minutes=15), expires_ago=timedelta(hours=3))
        with self.app.app_context():
            expire_stale_orders()
        new = self.place_order()
        self.assertNotEqual(self.order_row(new)["crypto_amount"], units)

    def test_ambiguous_transfer_is_left_for_manual_review(self):
        old = self.place_order()
        units = self.order_row(old)["crypto_amount"]
        self.backdate(old, created_ago=timedelta(hours=3, minutes=15), expires_ago=timedelta(hours=3))
        with self.app.app_context():
            expire_stale_orders()
        new = self.place_order()
        # 人为制造金额冲突（例如旧版本遗留数据）
        self.execute("UPDATE orders SET crypto_amount = ? WHERE order_no = ?", (units, new))
        self.scan(self.transfer(units))
        self.assertEqual(self.order_row(new)["status"], "pending")
        self.assertEqual(self.order_row(old)["status"], "expired")
        self.assertEqual(self.rows("SELECT status FROM crypto_transfers")[0]["status"], "unmatched")

    def test_manual_confirm_cannot_reuse_auto_matched_transfer(self):
        first = self.place_order()
        second = self.place_order()
        tx = "a" * 64
        self.scan(self.transfer(self.order_row(first)["crypto_amount"], tx=tx))
        self.assertEqual(self.order_row(first)["status"], "fulfilled")
        admin = self.admin_client()
        for reference in (tx, tx.upper()):
            admin.post(f"/test-admin/orders/{second}/confirm-paid", data={
                "reference": reference,
                "csrf_token": self.token(admin, "/test-admin/orders"),
            })
        # 未登记的 64 位交易号同样拒绝（需先扫描入账）
        admin.post(f"/test-admin/orders/{second}/confirm-paid", data={
            "reference": "c" * 64,
            "csrf_token": self.token(admin, "/test-admin/orders"),
        })
        self.assertEqual(self.order_row(second)["status"], "pending")
        self.assertEqual(len(self.rows("SELECT * FROM cards WHERE status = 'sold'")), 1)

    def test_manual_confirm_claims_registered_transfer(self):
        order_no = self.place_order()
        tx = "d" * 64
        self.scan(self.transfer(1_000_000, tx=tx))  # 金额不符，未自动匹配
        admin = self.admin_client()
        admin.post(f"/test-admin/orders/{order_no}/confirm-paid", data={
            "reference": tx, "csrf_token": self.token(admin, "/test-admin/orders"),
        })
        self.assertEqual(self.order_row(order_no)["status"], "fulfilled")
        transfer = self.rows("SELECT * FROM crypto_transfers")[0]
        self.assertEqual((transfer["status"], transfer["order_no"]), ("matched", order_no))
        self.assertEqual(self.rows("SELECT trade_no FROM payment_events")[0]["trade_no"], tx)

    def test_scanner_keeps_watching_address_of_open_orders_after_change(self):
        old_order = self.place_order()
        new_address = tron_address(b"new-shop")
        config = dict(crypto.DEFAULT_CONFIG, address=new_address, cny_per_usdt="7.20")
        self.execute(
            "UPDATE payment_providers SET config_json = ? WHERE code = 'usdt_trc20'",
            (json.dumps(config),),
        )
        units = self.order_row(old_order)["crypto_amount"]
        seen = []

        def fetch(cfg, since):
            seen.append(cfg.address)
            if cfg.address == SHOP_ADDRESS:
                return [self.transfer(units)]
            return []

        with self.app.app_context():
            provider = get_db().execute(
                "SELECT * FROM payment_providers WHERE code = 'usdt_trc20'"
            ).fetchone()
            crypto.scan_provider(provider, fetch=fetch)
        self.assertIn(SHOP_ADDRESS, seen)
        self.assertEqual(self.order_row(old_order)["status"], "fulfilled")

    def test_no_network_call_without_open_orders(self):
        with patch.object(crypto, "fetch_transfers", side_effect=AssertionError("network")):
            result = self.scan()
        self.assertFalse(result["scanned"])

    def test_trongrid_response_parsing_and_pagination(self):
        cfg = crypto.parse_config({"address": SHOP_ADDRESS})
        usdt = {"address": crypto.MAINNET_USDT_CONTRACT, "decimals": 6, "symbol": "USDT"}
        fake = {"address": tron_address(b"fake-token"), "decimals": 6, "symbol": "USDT"}
        pages = [
            {"success": True, "meta": {"fingerprint": "next"}, "data": [
                {"transaction_id": "A", "type": "Transfer", "from": BUYER_ADDRESS,
                 "to": SHOP_ADDRESS, "value": "1720000", "block_timestamp": 1_762_000_000_000,
                 "token_info": usdt},
                {"transaction_id": "FAKE", "type": "Transfer", "from": BUYER_ADDRESS,
                 "to": SHOP_ADDRESS, "value": "1720000", "block_timestamp": 1_762_000_000_000,
                 "token_info": fake},
            ]},
            {"success": True, "meta": {}, "data": [
                {"transaction_id": "B", "type": "Transfer", "from": BUYER_ADDRESS,
                 "to": SHOP_ADDRESS, "value": "5000000", "block_timestamp": 1_762_000_060_000,
                 "token_info": usdt},
            ]},
        ]
        seen_urls = []

        def fake_urlopen(request, timeout):
            seen_urls.append(request.full_url)
            return io.BytesIO(json.dumps(pages[len(seen_urls) - 1]).encode())

        with patch("urllib.request.urlopen", fake_urlopen):
            transfers = crypto.fetch_transfers(cfg, datetime.now(UTC))
        self.assertEqual([t.tx_id for t in transfers], ["A", "B"])  # 假币被过滤
        self.assertEqual(transfers[0].units, 1_720_000)
        self.assertIn("only_confirmed=true", seen_urls[0])
        self.assertIn("fingerprint=next", seen_urls[1])


class AdminOrderCleanupTests(CryptoTestBase):
    """后台关闭待付款订单、删除没付过款的过期订单。"""

    def act(self, order_no, action):
        admin = self.admin_client()
        return admin.post(f"/test-admin/orders/{order_no}/{action}", data={
            "csrf_token": self.token(admin, "/test-admin/orders"),
        }, follow_redirects=True).get_data(as_text=True)

    def reserved(self):
        return len(self.rows("SELECT 1 FROM cards WHERE status = 'reserved'"))

    def test_closing_a_pending_order_expires_it_and_frees_the_stock(self):
        order_no = self.place_order()
        self.assertEqual(self.reserved(), 1)
        self.assertIn("已关闭", self.act(order_no, "close"))
        order = self.order_row(order_no)
        self.assertEqual((order["status"], order["error_message"]), ("expired", "订单已被管理员关闭。"))
        self.assertLessEqual(order["expires_at"], datetime.now(UTC).isoformat())
        self.assertEqual(self.reserved(), 0)
        self.assertIn("只能关闭待付款的订单", self.act(order_no, "close"))

    def test_money_sent_before_closing_still_delivers(self):
        order_no = self.place_order()
        self.backdate(order_no, created_ago=timedelta(minutes=5), expires_ago=timedelta(minutes=-10))
        units = self.order_row(order_no)["crypto_amount"]
        paid = datetime.now(UTC) - timedelta(minutes=2)
        self.act(order_no, "close")
        self.scan(self.transfer(units, when=iso(paid)))
        self.assertEqual(self.order_row(order_no)["status"], "fulfilled")

    def test_money_sent_after_closing_is_kept_for_the_admin(self):
        order_no = self.place_order()
        self.backdate(order_no, created_ago=timedelta(minutes=5), expires_ago=timedelta(minutes=-10))
        units = self.order_row(order_no)["crypto_amount"]
        self.act(order_no, "close")
        self.scan(self.transfer(units, when=iso(datetime.now(UTC) + timedelta(seconds=5))))
        self.assertEqual(self.order_row(order_no)["status"], "abnormal")
        self.assertIn("只能删除", self.act(order_no, "delete"))
        self.assertEqual(self.order_row(order_no)["status"], "abnormal")

    def test_deleting_waits_until_late_payments_are_over(self):
        order_no = self.place_order()
        self.assertIn("只能删除", self.act(order_no, "delete"))
        self.act(order_no, "close")
        self.assertIn("分钟后再删除", self.act(order_no, "delete"))
        self.assertEqual(self.order_row(order_no)["status"], "expired")
        self.backdate(order_no, created_ago=timedelta(days=5), expires_ago=timedelta(days=4))
        self.assertIn("已删除", self.act(order_no, "delete"))
        self.assertEqual(self.rows("SELECT * FROM orders"), [])
        self.assertEqual(self.reserved(), 0)

    def test_orders_with_a_payment_are_never_deleted(self):
        paid = self.place_order()
        self.scan(self.transfer(self.order_row(paid)["crypto_amount"]))
        self.assertIn("只能删除", self.act(paid, "delete"))
        self.assertIn("只能关闭", self.act(paid, "close"))
        self.assertEqual(self.order_row(paid)["status"], "fulfilled")
        linked = self.place_order(self.app.test_client())
        self.backdate(linked, created_ago=timedelta(days=5), expires_ago=timedelta(days=4))
        self.execute("UPDATE orders SET status = 'expired' WHERE order_no = ?", (linked,))
        self.execute("UPDATE crypto_transfers SET order_no = ?", (linked,))
        self.assertIn("有收款记录", self.act(linked, "delete"))
        self.assertEqual(self.order_row(linked)["status"], "expired")

    def test_buttons_match_the_status_and_need_a_login(self):
        order_no = self.place_order()
        page = self.admin_client().get("/test-admin/orders").get_data(as_text=True)
        self.assertIn("待付款", page)
        self.assertIn(f"/orders/{order_no}/close", page)
        self.assertNotIn(f"/orders/{order_no}/delete", page)
        self.act(order_no, "close")
        page = self.admin_client().get("/test-admin/orders").get_data(as_text=True)
        self.assertIn("已过期", page)
        self.assertIn(f"/orders/{order_no}/delete", page)
        self.assertNotIn(f"/orders/{order_no}/close", page)
        visitor = self.app.test_client()
        visitor.post(f"/test-admin/orders/{order_no}/delete", data={"csrf_token": self.token(visitor, "/order-query")})
        self.assertEqual(self.order_row(order_no)["status"], "expired")


class CurrencyAndLoginTests(CryptoTestBase):
    """复用上面的环境（已启用 USDT 通道、有一个人民币商品）。"""

    def test_usd_and_usdt_products_are_charged_one_to_one(self):
        for currency in ("USD", "USDT"):
            with self.subTest(currency=currency):
                self.execute("UPDATE products SET currency = ? WHERE id = ?", (currency, self.product))
                order_no = self.place_order()
                order = self.order_row(order_no)
                self.assertEqual(order["currency"], currency)
                # 12.34 USD/USDT -> 12.34 USDT 起，不经过人民币汇率
                self.assertGreaterEqual(order["crypto_amount"], 12_340_000)
                self.assertLess(order["crypto_amount"], 12_400_000)
                page = self.client.get(f"/checkout/{order_no}").get_data(as_text=True)
                self.assertIn("12.34", page)

    def test_usdt_priced_product_is_paid_only_with_usdt(self):
        # 整数 U 价：3.00 USDT 就收 3.00，不经过汇率
        self.execute("UPDATE products SET currency = 'USDT', price_cents = 300 WHERE id = ?", (self.product,))
        self.execute("UPDATE payment_providers SET is_enabled = 1 WHERE code = 'alipay'")
        page = self.client.get(f"/buy/{self.product}").get_data(as_text=True)
        self.assertIn('value="usdt_trc20"', page)
        self.assertNotIn('value="alipay"', page)
        self.assertEqual(self.order_row(self.place_order())["crypto_amount"], 3_000_000)
        # 绕过页面直接提交人民币通道也不行
        self.post_order(self.app.test_client(), provider="alipay")
        self.assertEqual(len(self.rows("SELECT * FROM orders")), 1)

    def test_cny_product_can_be_kept_off_usdt(self):
        self.execute("UPDATE payment_providers SET is_enabled = 1 WHERE code = 'alipay'")
        # 默认：人民币商品两种都能付
        page = self.client.get(f"/buy/{self.product}").get_data(as_text=True)
        self.assertIn('value="usdt_trc20"', page)
        with patch.dict(os.environ, {"ALLOW_USDT_FOR_CNY": "0"}):
            isolated = create_app()
        isolated.config.update(TESTING=True)
        client = isolated.test_client()
        page = client.get(f"/buy/{self.product}").get_data(as_text=True)
        self.assertNotIn('value="usdt_trc20"', page)
        self.assertIn('value="alipay"', page)
        response = client.post("/orders", data={
            "product_id": str(self.product), "quantity": "1", "contact": "buyer@example.com",
            "query_password": "buyer-password", "payment_provider": "usdt_trc20",
            "csrf_token": FormTokens(page).token,
        }, follow_redirects=True)
        self.assertIn("不支持这种支付方式", response.get_data(as_text=True))
        self.assertEqual(len(self.rows("SELECT * FROM orders")), 0)

    def test_admin_can_choose_product_currency(self):
        admin = self.admin_client()
        category = self.rows("SELECT id FROM categories LIMIT 1")[0]["id"]
        form = admin.get("/test-admin/products/new").get_data(as_text=True)
        self.assertIn('name="currency"', form)
        admin.post("/test-admin/products/new", data={
            "category_id": str(category), "name": "Dollar item", "price": "9.99",
            "currency": "usd", "status": "active", "sort_order": "100", "buy_limit": "1",
            "csrf_token": FormTokens(form).token,
        })
        product = self.rows("SELECT * FROM products WHERE name = 'Dollar item'")[0]
        self.assertEqual((product["currency"], product["price_cents"]), ("USD", 999))
        self.assertIn("$9.99", self.client.get("/").get_data(as_text=True))

    def login_attempt(self, client, password, headers=None):
        return client.post("/test-admin/login", data={
            "username": "operator@example.com", "password": password,
            "csrf_token": self.token(client, "/test-admin/login"),
        }, headers=headers or {})

    def test_login_locks_after_repeated_failures(self):
        client = self.app.test_client()
        for _ in range(5):
            self.assertEqual(self.login_attempt(client, "wrong").status_code, 200)
        locked = self.login_attempt(client, "test-operator-password")
        self.assertEqual(locked.status_code, 429)
        self.assertNotIn("admin_user_id", self.session_of(client))

    def test_forwarded_ip_is_ignored_unless_proxy_is_trusted(self):
        client = self.app.test_client()
        # 未配置可信代理：伪造不同的 X-Forwarded-For 也绕不过限制
        for index in range(5):
            self.login_attempt(client, "wrong", {"X-Forwarded-For": f"10.0.0.{index}"})
        locked = self.login_attempt(client, "test-operator-password", {"X-Forwarded-For": "10.0.0.99"})
        self.assertEqual(locked.status_code, 429)

        with patch.dict(os.environ, {"TRUSTED_PROXY_COUNT": "1"}):
            proxied = create_app()
        proxied.config.update(TESTING=True)
        client = proxied.test_client()
        for _ in range(5):
            self.login_attempt(client, "wrong", {"X-Forwarded-For": "203.0.113.5"})
        other_ip = self.login_attempt(
            client, "test-operator-password", {"X-Forwarded-For": "203.0.113.6"}
        )
        self.assertEqual(other_ip.status_code, 302)

    def session_of(self, client):
        with client.session_transaction() as session:
            return dict(session)


class LedgerConsistencyTests(CryptoTestBase):
    """第三轮审查与本地渗透测试的回归用例。"""

    def admin_confirm(self, order_no, reference):
        admin = self.admin_client()
        return admin.post(f"/test-admin/orders/{order_no}/confirm-paid", data={
            "reference": reference, "csrf_token": self.token(admin, "/test-admin/orders"),
        }, follow_redirects=True)

    def test_fulfilled_amount_is_not_reused_and_duplicate_payment_stays_unmatched(self):
        first = self.place_order()
        units = self.order_row(first)["crypto_amount"]
        self.scan(self.transfer(units, tx="T1"))
        self.assertEqual(self.order_row(first)["status"], "fulfilled")
        second = self.place_order(self.app.test_client())
        self.assertNotEqual(self.order_row(second)["crypto_amount"], units)
        self.scan(self.transfer(units, tx="T2"))  # 旧买家重复付款
        self.assertEqual(self.order_row(second)["status"], "pending")
        statuses = {r["tx_id"]: r["status"] for r in self.rows("SELECT * FROM crypto_transfers")}
        self.assertEqual(statuses["T2"], "unmatched")

    def test_every_transfer_in_one_transaction_is_recorded(self):
        first = self.place_order()
        second = self.place_order(self.app.test_client())
        when = utcnow()
        self.scan(
            crypto.Transfer("BATCH", BUYER_ADDRESS, SHOP_ADDRESS, self.order_row(first)["crypto_amount"], when),
            crypto.Transfer("BATCH", BUYER_ADDRESS, SHOP_ADDRESS, self.order_row(second)["crypto_amount"], when),
        )
        self.assertEqual(self.order_row(first)["status"], "fulfilled")
        self.assertEqual(self.order_row(second)["status"], "fulfilled")
        self.assertEqual(sorted(r["tx_id"] for r in self.rows("SELECT tx_id FROM crypto_transfers")),
                         ["BATCH", "BATCH#2"])
        # 重复扫描结果稳定，不会多记
        self.scan(
            crypto.Transfer("BATCH", BUYER_ADDRESS, SHOP_ADDRESS, self.order_row(second)["crypto_amount"], when),
            crypto.Transfer("BATCH", BUYER_ADDRESS, SHOP_ADDRESS, self.order_row(first)["crypto_amount"], when),
        )
        self.assertEqual(len(self.rows("SELECT * FROM crypto_transfers")), 2)
        self.assertEqual(len(self.rows("SELECT * FROM payment_events")), 2)

    def test_manual_confirm_recognises_explorer_links(self):
        first = self.place_order()
        second = self.place_order(self.app.test_client())
        tx = "e" * 64
        self.scan(self.transfer(self.order_row(first)["crypto_amount"], tx=tx))
        for reference in (f"https://tronscan.org/#/transaction/{tx}", f"付款 {tx.upper()} 已核实"):
            self.admin_confirm(second, reference)
        self.assertEqual(self.order_row(second)["status"], "pending")
        self.assertEqual(len(self.rows("SELECT * FROM cards WHERE status = 'sold'")), 1)

    def test_manual_confirm_with_multi_transfer_tx_requires_choosing_one(self):
        order_no = self.place_order()
        tx = "f" * 64
        when = utcnow()
        self.scan(crypto.Transfer(tx, BUYER_ADDRESS, SHOP_ADDRESS, 1_000_000, when),
                  crypto.Transfer(tx, BUYER_ADDRESS, SHOP_ADDRESS, 2_000_000, when))
        self.admin_confirm(order_no, tx)
        self.assertEqual(self.order_row(order_no)["status"], "pending")

    def test_extra_transfer_cannot_be_assigned_to_fulfilled_order(self):
        first = self.place_order()
        self.place_order(self.app.test_client())  # 保持有未结清订单，扫描才会运行
        self.scan(self.transfer(self.order_row(first)["crypto_amount"], tx="T1"))
        self.scan(self.transfer(9_990_000, tx="T2"))  # 多付的一笔
        with self.app.app_context(), self.assertRaises(ValueError):
            crypto.assign_transfer("usdt_trc20", "T2", first, admin_override=True)
        statuses = {r["tx_id"]: (r["status"], r["order_no"]) for r in self.rows("SELECT * FROM crypto_transfers")}
        self.assertEqual(statuses["T2"], ("unmatched", None))
        self.assertEqual(statuses["T1"], ("matched", first))

    def test_transfer_status_rolls_back_with_failed_fulfilment(self):
        order_no = self.place_order()
        units = self.order_row(order_no)["crypto_amount"]
        import app.main as main_module
        # 在发卡事务中途（写入支付记录时）模拟崩溃
        with patch.object(main_module.json, "dumps", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.scan(self.transfer(units, tx="T1"))
        # 发卡事务未提交，入账也保持未匹配，下次扫描可以重试
        self.assertEqual(self.order_row(order_no)["status"], "pending")
        self.assertEqual(self.rows("SELECT status FROM crypto_transfers")[0]["status"], "unmatched")
        self.scan(self.transfer(units, tx="T1"))
        self.assertEqual(self.order_row(order_no)["status"], "fulfilled")
        self.assertEqual(self.rows("SELECT status FROM crypto_transfers")[0]["status"], "matched")

    def test_contract_change_blocked_while_orders_open(self):
        self.place_order()
        admin = self.admin_client()
        page = "/test-admin/payments/usdt_trc20/edit"

        def save(**overrides):
            config = dict(crypto.DEFAULT_CONFIG, address=SHOP_ADDRESS, **overrides)
            admin.post(page, data={
                "name": "USDT", "fee_rate": "0", "is_enabled": "1",
                "config_json": json.dumps(config), "csrf_token": self.token(admin, page),
            })
            return json.loads(self.rows(
                "SELECT config_json FROM payment_providers WHERE code = 'usdt_trc20'")[0]["config_json"])

        self.assertEqual(save(api_base="https://nile.trongrid.io")["api_base"], crypto.DEFAULT_API_BASE)
        self.assertEqual(save(cny_per_usdt="7.10")["cny_per_usdt"], "7.10")  # 其他配置照常可改

if __name__ == "__main__":
    unittest.main()


BSC_ADDRESS = "0x" + hashlib.sha256(b"bsc-shop").hexdigest()[:40]
BSC_BUYER = "0x" + hashlib.sha256(b"bsc-buyer").hexdigest()[:40]


def bsc_log(units6, *, to=BSC_ADDRESS, tx="ab" * 32, stamp=None, contract=crypto.BSC_USDT_CONTRACT, extra=0):
    """构造一条 eth_getLogs 返回的 USDT Transfer 事件（BSC 上 18 位小数）。"""
    return {
        "address": contract,
        "topics": [crypto.TRANSFER_TOPIC, "0x" + "0" * 24 + BSC_BUYER[2:], "0x" + "0" * 24 + to[2:]],
        "data": hex(units6 * 10**12 + extra),
        "transactionHash": "0x" + tx,
        "blockTimestamp": hex(int(stamp if stamp is not None else time.time())),
        "removed": False,
    }


class BscTests(CryptoTestBase):
    """USDT (BEP20 / BSC) 通道：和 TRC20 共用匹配逻辑，地址、精度和查询方式不同。"""

    def setUp(self):
        super().setUp()
        config = dict(crypto.BSC_DEFAULT_CONFIG, address=BSC_ADDRESS.upper().replace("0X", "0x"))
        self.execute(
            "UPDATE payment_providers SET is_enabled = 1, config_json = ? WHERE code = 'usdt_bep20'",
            (json.dumps(config),),
        )
        self.execute("UPDATE products SET currency = 'USDT', price_cents = 350 WHERE id = ?", (self.product,))

    def bsc_order(self, client=None):
        response = self.post_order(client, provider="usdt_bep20")
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        return response.location.rsplit("/", 1)[1]

    def bsc_scan(self, *logs):
        with self.app.app_context():
            provider = get_db().execute("SELECT * FROM payment_providers WHERE code = 'usdt_bep20'").fetchone()
            cfg = crypto.parse_config(provider["config_json"], provider["provider_type"])
            since = datetime.now(UTC) - timedelta(hours=1)
            transfers = [t for t in (crypto._parse_bep20_log(l, cfg, since) for l in logs) if t]
            return crypto.scan_provider(provider, fetch=lambda c, s: transfers)

    def test_bsc_address_and_config(self):
        self.assertTrue(crypto.is_valid_evm_address(BSC_ADDRESS))
        self.assertFalse(crypto.is_valid_evm_address(SHOP_ADDRESS))
        self.assertFalse(crypto.is_valid_evm_address(BSC_ADDRESS[:-1]))
        with self.assertRaises(crypto.CryptoConfigError):
            crypto.parse_config({"address": SHOP_ADDRESS}, crypto.BSC_PROVIDER_TYPE)
        with self.assertRaises(crypto.CryptoConfigError):  # TRC20 通道不收 0x 地址
            crypto.parse_config({"address": BSC_ADDRESS}, crypto.PROVIDER_TYPE)
        cfg = crypto.parse_config({"address": BSC_ADDRESS.upper().replace("0X", "0x")}, crypto.BSC_PROVIDER_TYPE)
        self.assertEqual((cfg.address, cfg.network, cfg.token_decimals), (BSC_ADDRESS, "usdt_bep20", 18))

    def test_log_parsing(self):
        cfg = crypto.parse_config({"address": BSC_ADDRESS}, crypto.BSC_PROVIDER_TYPE)
        since = datetime.now(UTC) - timedelta(hours=1)
        t = crypto._parse_bep20_log(bsc_log(3_500_000), cfg, since)
        self.assertEqual((t.units, t.tx_id, t.to_address, t.from_address), (3_500_000, "ab" * 32, BSC_ADDRESS, BSC_BUYER))
        # 超过 6 位小数的零头舍去（多付零头不影响匹配）
        self.assertEqual(crypto._parse_bep20_log(bsc_log(3_500_000, extra=7), cfg, since).units, 3_500_000)
        self.assertIsNone(crypto._parse_bep20_log(bsc_log(1, contract="0x" + "1" * 40), cfg, since))
        self.assertIsNone(crypto._parse_bep20_log(bsc_log(1, to="0x" + "2" * 40), cfg, since))
        self.assertIsNone(crypto._parse_bep20_log(dict(bsc_log(1), removed=True), cfg, since))
        self.assertIsNone(crypto._parse_bep20_log(bsc_log(1, stamp=time.time() - 7200), cfg, since))

    def test_fetch_queries_finalized_blocks_in_chunks(self):
        cfg = crypto.parse_config({"address": BSC_ADDRESS, "block_range": 1000}, crypto.BSC_PROVIDER_TYPE)
        now = int(time.time())
        calls = []

        def fake_rpc(c, method, params):
            calls.append((method, params))
            if method == "eth_getBlockByNumber":
                if params[0] == "finalized":
                    return {"number": hex(100_000), "timestamp": hex(now)}
                return {"number": params[0], "timestamp": hex(now - 5000)}  # 10000 个块 5000 秒：0.5 秒一块
            return [bsc_log(3_500_000, stamp=now - 60)] if params[0]["toBlock"] == hex(100_000) else []

        with patch.object(crypto, "_rpc", side_effect=fake_rpc):
            transfers = crypto.fetch_transfers(cfg, datetime.now(UTC) - timedelta(minutes=30))
        self.assertEqual([t.units for t in transfers], [3_500_000])
        ranges = [(int(p[0]["fromBlock"], 16), int(p[0]["toBlock"], 16)) for m, p in calls if m == "eth_getLogs"]
        self.assertTrue(all(b - a < 1000 for a, b in ranges))
        self.assertEqual(ranges[-1][1], 100_000)  # 只查到 finalized 区块
        self.assertLessEqual(ranges[0][0], 100_000 - 3600)  # 30 分钟 ≈ 3600 块，再留余量
        self.assertTrue(all(p[0]["topics"][2].endswith(BSC_ADDRESS[2:]) for m, p in calls if m == "eth_getLogs"))

    def test_bsc_order_is_fulfilled_by_exact_transfer(self):
        order_no = self.bsc_order()
        order = self.order_row(order_no)
        self.assertEqual((order["crypto_amount"], order["crypto_address"]), (3_500_000, BSC_ADDRESS))
        page = self.client.get(f"/checkout/{order_no}").get_data(as_text=True)
        self.assertIn("BEP20", page)
        self.assertIn("只能用", page)
        self.assertIn("ERC20", page)  # 提醒以太坊系网络地址长得一样
        self.assertIn(BSC_ADDRESS, page)
        self.bsc_scan(bsc_log(3_500_000))
        order = self.order_row(order_no)
        self.assertEqual(order["status"], "fulfilled")
        self.assertEqual(order["payment_trade_no"], "ab" * 32)

    def test_networks_have_separate_amounts(self):
        trc = self.order_row(self.place_order())
        bsc = self.order_row(self.bsc_order(self.app.test_client()))
        # 两个通道各自从整数金额开始分配，不会互相挤出尾数
        self.assertEqual((trc["crypto_amount"], bsc["crypto_amount"]), (3_500_000, 3_500_000))
        # TRC20 的入账不会发给 BSC 订单
        self.scan(self.transfer(3_500_000))
        self.assertEqual(self.order_row(trc["order_no"])["status"], "fulfilled")
        self.assertEqual(self.order_row(bsc["order_no"])["status"], "pending")

    def test_buy_page_offers_both_networks_and_explorer_hash(self):
        page = self.client.get(f"/buy/{self.product}").get_data(as_text=True)
        self.assertIn('value="usdt_trc20"', page)
        self.assertIn('value="usdt_bep20"', page)
        self.assertEqual(crypto.extract_tx_hash("https://bscscan.com/tx/0x" + "Cd" * 32), "cd" * 32)


class FaviconTests(CryptoTestBase):
    def test_favicon_is_linked_and_served(self):
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("favicon.svg", page)
        self.assertIn("apple-touch-icon.png", page)
        ico = self.client.get("/favicon.ico")
        self.assertEqual(ico.status_code, 200)
        self.assertEqual(ico.data[:4], b"\x00\x00\x01\x00")
        ico.close()
        svg = self.client.get("/static/favicon.svg")
        self.assertIn(b"<svg", svg.data)
        svg.close()


class StockDisplayTests(CryptoTestBase):
    def test_stock_can_be_hidden(self):
        self.assertIn("库存", self.client.get(f"/buy/{self.product}").get_data(as_text=True))
        with patch.dict(os.environ, {"SHOW_STOCK": "0"}):
            hidden = create_app()
        hidden.config.update(TESTING=True)
        client = hidden.test_client()
        self.assertNotIn("库存", client.get("/").get_data(as_text=True))
        self.assertNotIn("库存", client.get(f"/buy/{self.product}").get_data(as_text=True))
        self.execute("UPDATE cards SET status = 'sold'")
        self.assertIn("已售罄", client.get("/").get_data(as_text=True))
        self.assertIn("已售罄", client.get(f"/buy/{self.product}").get_data(as_text=True))

