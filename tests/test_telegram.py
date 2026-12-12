"""Telegram 入群商品：付款后生成一次性邀请链接；以及两家店共用收款地址时按金额奇偶隔离。

Telegram 接口全部用假 opener 替换，不访问网络。
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from unittest.mock import patch

from app import crypto, telegram
from app.db import get_db, utcnow
from app.main import create_app

from tests.test_crypto import CryptoTestBase

TOKEN = "123456789:" + "A" * 35
CHAT = "-1001234567890"


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeTelegram:
    """按方法名返回结果；fail=True 时 createChatInviteLink 报错。"""

    def __init__(self, fail=False, admin=True):
        self.calls = []
        self.fail = fail
        self.admin = admin
        self.links = 0

    def __call__(self, request, timeout):
        method = request.full_url.rsplit("/", 1)[1]
        params = json.loads(request.data or b"{}")
        self.calls.append((method, params, request.full_url))
        if method == "getMe":
            result = {"id": 42, "username": "join_bot", "first_name": "Join"}
        elif method == "getChat":
            result = {"id": int(CHAT), "title": "VIP 群", "type": "supergroup"}
        elif method == "getChatMember":
            result = {"status": "administrator", "can_invite_users": True} if self.admin else {"status": "member"}
        elif method == "getUpdates":
            result = [{"update_id": 1, "my_chat_member": {"chat": {"id": int(CHAT), "title": "VIP 群", "type": "supergroup"}}}]
        elif method == "createChatInviteLink":
            if self.fail:
                return FakeResponse(json.dumps({"ok": False, "description": "Bad Request: not enough rights"}).encode())
            self.links += 1
            result = {"invite_link": f"https://t.me/+invite{self.links}", "member_limit": params.get("member_limit")}
        else:
            raise AssertionError(method)
        return FakeResponse(json.dumps({"ok": True, "result": result}).encode())


class TelegramTests(CryptoTestBase):
    def setUp(self):
        # 付款后的后台线程在测试里手动触发
        quiet = patch.object(telegram, "deliver_soon", lambda app: None)
        quiet.start()
        self.addCleanup(quiet.stop)
        super().setUp()
        with self.app.app_context():
            db = get_db()
            now = utcnow()
            category = db.execute("SELECT id FROM categories LIMIT 1").fetchone()[0]
            self.tg_product = db.execute(
                """INSERT INTO products (category_id, name, price_cents, currency, status, buy_limit,
                       delivery_type, tg_chat_id, created_at, updated_at)
                   VALUES (?, 'VIP 群', 1000, 'USDT', 'active', 1, 'telegram', ?, ?, ?)""",
                (category, CHAT, now, now),
            ).lastrowid
            telegram.set_token(TOKEN)

    def order_tg(self, client=None):
        client = client or self.client
        response = client.post("/orders", data={
            "product_id": str(self.tg_product), "quantity": "1", "contact": "buyer@example.com",
            "query_password": "buyer-password", "payment_provider": "usdt_trc20",
            "csrf_token": self.token(client, f"/buy/{self.tg_product}"),
        })
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        return response.location.rsplit("/", 1)[1]

    def deliver(self, fake, **kw):
        with self.app.app_context():
            return telegram.deliver_pending(opener=fake, **kw)

    # ------------------------------------------------------------ tests

    def test_paid_order_gets_single_use_invite(self):
        page = self.client.get(f"/buy/{self.tg_product}").get_data(as_text=True)
        self.assertIn("入群链接", page)
        self.assertNotIn("购买数量", page)
        order_no = self.order_tg()
        order = self.order_row(order_no)
        self.assertEqual((order["delivery_type"], order["crypto_amount"]), ("telegram", 10_000_000))
        self.scan(self.transfer(10_000_000, tx="TXTG"))
        order = self.order_row(order_no)
        self.assertEqual((order["status"], order["delivered_content"]), ("fulfilled", ""))
        self.assertIn("正在生成", self.client.get(f"/checkout/{order_no}").get_data(as_text=True))
        status = self.client.get(f"/checkout/{order_no}/status").get_json()
        self.assertTrue(status["invite_pending"])

        fake = FakeTelegram()
        self.assertEqual(self.deliver(fake), 1)
        method, params, _ = fake.calls[-1]
        self.assertEqual((method, params["chat_id"], params["member_limit"]), ("createChatInviteLink", CHAT, 1))
        self.assertEqual(self.order_row(order_no)["delivered_content"], "https://t.me/+invite1")
        page = self.client.get(f"/checkout/{order_no}").get_data(as_text=True)
        self.assertIn("https://t.me/+invite1", page)
        self.assertIn("只能使用一次", page)
        self.assertFalse(self.client.get(f"/checkout/{order_no}/status").get_json()["invite_pending"])
        # 已发过的不会再生成
        self.assertEqual(self.deliver(fake), 0)
        self.assertEqual(fake.links, 1)
        # 换个浏览器要用密码查询
        other = self.app.test_client()
        self.assertNotIn("https://t.me/+invite1", other.get(f"/checkout/{order_no}").get_data(as_text=True))
        found = other.post("/order-query", data={
            "order_no": order_no, "contact": "buyer@example.com", "query_password": "buyer-password",
            "csrf_token": self.token(other, "/order-query"),
        }).get_data(as_text=True)
        self.assertIn("https://t.me/+invite1", found)

    def test_failure_is_recorded_and_retried(self):
        order_no = self.order_tg()
        self.scan(self.transfer(10_000_000, tx="TXF"))
        self.assertEqual(self.deliver(FakeTelegram(fail=True)), 0)
        order = self.order_row(order_no)
        self.assertEqual(order["delivered_content"], "")
        self.assertIn("not enough rights", order["error_message"])
        self.assertNotIn(TOKEN, order["error_message"])
        admin = self.admin_client()
        self.assertIn("重新生成入群链接", admin.get("/test-admin/orders").get_data(as_text=True))
        self.assertEqual(self.deliver(FakeTelegram()), 1)
        order = self.order_row(order_no)
        self.assertEqual((order["delivered_content"], order["error_message"]), ("https://t.me/+invite1", ""))

    def test_no_card_stock_needed_and_quantity_is_one(self):
        self.assertIn("付款后自动发入群链接", self.client.get("/").get_data(as_text=True))
        response = self.client.post("/orders", data={
            "product_id": str(self.tg_product), "quantity": "2", "contact": "buyer@example.com",
            "query_password": "buyer-password", "payment_provider": "usdt_trc20",
            "csrf_token": self.token(self.client, f"/buy/{self.tg_product}"),
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rows("SELECT * FROM orders WHERE product_id = ?", (self.tg_product,)), [])

    def test_cannot_buy_without_token(self):
        with self.app.app_context():
            telegram.clear_token()
        self.client.post("/orders", data={
            "product_id": str(self.tg_product), "quantity": "1", "contact": "buyer@example.com",
            "query_password": "buyer-password", "payment_provider": "usdt_trc20",
            "csrf_token": self.token(self.client, f"/buy/{self.tg_product}"),
        })
        self.assertEqual(self.rows("SELECT * FROM orders WHERE product_id = ?", (self.tg_product,)), [])

    def test_late_payment_after_expiry_still_delivers(self):
        from datetime import UTC, datetime, timedelta

        order_no = self.order_tg()
        self.backdate(order_no, created_ago=timedelta(minutes=30), expires_ago=timedelta(minutes=10))
        with self.app.app_context():
            from app.main import expire_stale_orders

            expire_stale_orders()
        paid = (datetime.now(UTC) - timedelta(minutes=20)).replace(microsecond=0).isoformat()
        self.scan(self.transfer(10_000_000, tx="TXL", when=paid))
        self.assertEqual(self.order_row(order_no)["status"], "fulfilled")
        self.assertEqual(self.deliver(FakeTelegram()), 1)

    def test_admin_page_token_and_checks(self):
        admin = self.admin_client()
        fake = FakeTelegram()
        with patch("urllib.request.urlopen", fake):
            page = admin.get("/test-admin/telegram").get_data(as_text=True)
            self.assertIn("@join_bot", page)
            self.assertIn(CHAT, page)
            self.assertIn("正常：VIP 群", page)
            self.assertNotIn(TOKEN, page)
            bad = admin.post("/test-admin/telegram", data={
                "action": "save_token", "token": "nope",
                "csrf_token": self.token(admin, "/test-admin/telegram"),
            }, follow_redirects=True).get_data(as_text=True)
            self.assertIn("token 格式不对", bad)
            new = "987654321:" + "B" * 35
            admin.post("/test-admin/telegram", data={
                "action": "save_token", "token": new,
                "csrf_token": self.token(admin, "/test-admin/telegram"),
            })
        with self.app.app_context():
            self.assertEqual(telegram.get_token(), new)
        with patch("urllib.request.urlopen", FakeTelegram(admin=False)):
            page = admin.get("/test-admin/telegram").get_data(as_text=True)
        self.assertIn("不是这个群的管理员", page)

    def test_product_form_validates_chat_id(self):
        admin = self.admin_client()
        data = {"name": "群", "price": "8", "currency": "USDT", "status": "active", "sort_order": "1",
                "buy_limit": "3", "delivery_type": "telegram", "tg_chat_id": "abc"}
        page = admin.post("/test-admin/products/new", data={**data, "csrf_token": self.token(admin, "/test-admin/products/new")},
                          follow_redirects=True).get_data(as_text=True)
        self.assertIn("请填写群组 ID", page)
        admin.post("/test-admin/products/new", data={**data, "tg_chat_id": "@vip_group",
                                                    "csrf_token": self.token(admin, "/test-admin/products/new")})
        product = self.rows("SELECT * FROM products WHERE name = '群'")[0]
        self.assertEqual((product["delivery_type"], product["tg_chat_id"], product["buy_limit"]), ("telegram", "@vip_group", 1))

    def test_scrub_hides_token(self):
        self.assertEqual(telegram.scrub(f"https://api.telegram.org/bot{TOKEN}/getMe failed"),
                         "https://api.telegram.org/bot<token>/getMe failed")


class ParityTests(CryptoTestBase):
    """两家店共用收款地址：一家只用偶数分，一家只用奇数分。"""

    def use_parity(self, parity):
        self.app.config["CRYPTO_AMOUNT_PARITY"] = parity
        self.app.config["ORDER_MAX_PENDING_PER_CONTACT"] = 10

    def test_allocation_respects_parity(self):
        self.execute("UPDATE products SET currency = 'USDT', price_cents = 1000 WHERE id = ?", (self.product,))
        self.use_parity("odd")
        first, second = self.place_order(), self.place_order(self.app.test_client())
        self.assertEqual([self.order_row(o)["crypto_amount"] for o in (first, second)], [10_010_000, 10_030_000])
        self.use_parity("even")
        third = self.place_order(self.app.test_client())
        self.assertEqual(self.order_row(third)["crypto_amount"], 10_000_000)

    def test_other_shops_amounts_are_ignored(self):
        self.execute("UPDATE products SET currency = 'USDT', price_cents = 1000 WHERE id = ?", (self.product,))
        self.use_parity("odd")
        order_no = self.place_order()
        result = self.scan(self.transfer(10_000_000, tx="OTHER"), self.transfer(10_010_000, tx="MINE"))
        self.assertEqual(result["results"], {"ignored": 1, "matched": 1})
        self.assertEqual(self.order_row(order_no)["status"], "fulfilled")
        self.assertEqual(self.rows("SELECT status FROM crypto_transfers WHERE tx_id = 'OTHER'")[0]["status"], "ignored")

    def test_env_setting(self):
        with patch.dict(os.environ, {"CRYPTO_AMOUNT_PARITY": "Odd"}):
            self.assertEqual(create_app().config["CRYPTO_AMOUNT_PARITY"], "odd")
        with patch.dict(os.environ, {"CRYPTO_AMOUNT_PARITY": "weird"}):
            self.assertEqual(create_app().config["CRYPTO_AMOUNT_PARITY"], "any")
        self.assertTrue(crypto.amount_parity_ok(10_005_000, "any"))
        self.assertFalse(crypto.amount_parity_ok(10_005_000, "odd"))


class SiteThemeTests(CryptoTestBase):
    def test_default_theme_unchanged(self):
        page = self.client.get("/").get_data(as_text=True)
        self.assertNotIn("data-site=", page)
        self.assertIn("/static/favicon.svg", page)

    def test_nightfall_theme_and_icons(self):
        with patch.dict(os.environ, {"SITE_THEME": "Nightfall"}):
            app = create_app()
        app.config.update(TESTING=True)
        client = app.test_client()
        page = client.get("/").get_data(as_text=True)
        self.assertIn('data-site="nightfall"', page)
        self.assertIn("/static/sites/nightfall/favicon.svg?v=", page)
        self.assertRegex(page, r"/static/style.css\?v=[0-9a-f]{10}")
        self.assertIn('content="#6a3cff"', page)
        icon = client.get("/favicon.ico")
        self.assertEqual(icon.status_code, 200)
        self.assertEqual(icon.data, (Path(app.static_folder) / "sites/nightfall/favicon.ico").read_bytes())
        icon.close()
        with patch.dict(os.environ, {"SITE_THEME": "unknown"}):
            self.assertEqual(create_app().config["SITE_THEME"], "")

    def test_site_kind_wording(self):
        page = self.client.get("/order-query").get_data(as_text=True)
        self.assertIn("取卡密码", page)
        with patch.dict(os.environ, {"SITE_KIND": "telegram"}):
            app = create_app()
        app.config.update(TESTING=True)
        client = app.test_client()
        self.assertIn("自助入群", client.get("/").get_data(as_text=True))
        page = client.get("/order-query").get_data(as_text=True)
        self.assertIn("查询密码", page)
        self.assertNotIn("取卡密码", page)
