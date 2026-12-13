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


CHAT2 = "-1009876543210"
TITLES = {CHAT: "VIP 群", CHAT2: "资源群"}


class FakeTelegram:
    """按方法名返回结果；fail=True 时 createChatInviteLink 报错，fail_chat 只让这个群报错。"""

    def __init__(self, fail=False, admin=True, updates=None, fail_chat=None, member_status="left"):
        self.member_status = member_status
        self.calls = []
        self.fail = fail
        self.fail_chat = fail_chat
        self.admin = admin
        self.links = 0
        self.updates = updates or []

    def sent(self):
        return [params for method, params, _ in self.calls if method == "sendMessage"]

    def __call__(self, request, timeout):
        method = request.full_url.rsplit("/", 1)[1]
        params = json.loads(request.data or b"{}")
        self.calls.append((method, params, request.full_url))
        if method == "getMe":
            result = {"id": 42, "username": "join_bot", "first_name": "Join"}
        elif method == "getChat":
            result = {"id": int(params["chat_id"]), "title": TITLES[params["chat_id"]], "type": "supergroup"}
        elif method == "getChatMember" and params["user_id"] != 42:  # 买家在群里的状态
            result = {"status": self.member_status}
        elif method == "getChatMember":
            result = {"status": "administrator", "can_invite_users": True} if self.admin else {"status": "member"}
        elif method == "getUpdates":
            result = [update for update in self.updates if update["update_id"] >= params.get("offset", 0)]
        elif method in {"sendMessage", "revokeChatInviteLink", "answerCallbackQuery",
                        "setMyCommands", "setMyDescription", "setMyShortDescription"}:
            result = {}
        elif method == "createChatInviteLink":
            if self.fail or params["chat_id"] == self.fail_chat:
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
            telegram.set_token(TOKEN, "join_bot")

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

    def poll(self, fake):
        with self.app.app_context():
            return telegram.poll_once(opener=fake)

    def pay(self, order_no, tx):
        self.scan(self.transfer(self.order_row(order_no)["crypto_amount"], tx=tx))
        self.assertEqual(self.order_row(order_no)["status"], "fulfilled")

    def set_chats(self, chats):
        with self.app.app_context():
            get_db().execute("UPDATE products SET tg_chat_id = ? WHERE id = ?", (chats, self.tg_product))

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
        self.assertEqual(self.order_row(order_no)["delivered_content"], f"{CHAT}\tVIP 群\thttps://t.me/+invite1")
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
        self.assertEqual((order["delivered_content"], order["error_message"]), (f"{CHAT}\tVIP 群\thttps://t.me/+invite1", ""))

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
        self.poll(FakeTelegram(updates=[{"update_id": 1, "my_chat_member": {
            "chat": {"id": int(CHAT2), "title": "资源群", "type": "supergroup"},
            "new_chat_member": {"status": "administrator"}}}]))
        fake = FakeTelegram()
        with patch("urllib.request.urlopen", fake):
            page = admin.get("/test-admin/telegram").get_data(as_text=True)
            self.assertIn("@join_bot", page)
            self.assertIn(CHAT2, page)  # 机器人所在的群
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
        page = admin.post("/test-admin/products/new", data={
            **data, "tg_chat_id": "-1001234567890\nabc", "csrf_token": self.token(admin, "/test-admin/products/new"),
        }, follow_redirects=True).get_data(as_text=True)
        self.assertIn("请填写群组 ID", page)
        admin.post("/test-admin/products/new", data={**data, "tg_chat_id": "@vip_group",
                                                    "csrf_token": self.token(admin, "/test-admin/products/new")})
        product = self.rows("SELECT * FROM products WHERE name = '群'")[0]
        self.assertEqual((product["delivery_type"], product["tg_chat_id"], product["buy_limit"]), ("telegram", "@vip_group", 1))
        # 套餐：多个群，换行 / 逗号 / 空格都行，去重
        admin.post("/test-admin/products/new", data={
            **data, "name": "全部群", "tg_chat_id": f"{CHAT}, {CHAT2}\r\n{CHAT}",
            "csrf_token": self.token(admin, "/test-admin/products/new"),
        })
        bundle = self.rows("SELECT * FROM products WHERE name = '全部群'")[0]
        self.assertEqual(bundle["tg_chat_id"], f"{CHAT}\n{CHAT2}")
        too_many = "\n".join(f"-100{n:010d}" for n in range(telegram.MAX_CHATS + 1))
        page = admin.post("/test-admin/products/new", data={
            **data, "name": "太多", "tg_chat_id": too_many, "csrf_token": self.token(admin, "/test-admin/products/new"),
        }, follow_redirects=True).get_data(as_text=True)
        self.assertIn(f"最多 {telegram.MAX_CHATS} 个群", page)

    def test_bundle_gets_one_link_per_group(self):
        self.set_chats(f"{CHAT}\n{CHAT2}")
        order_no = self.order_tg()
        self.pay(order_no, "TXB")
        fake = FakeTelegram()
        self.assertEqual(self.deliver(fake), 1)
        invites = [params["chat_id"] for method, params, _ in fake.calls if method == "createChatInviteLink"]
        self.assertEqual(invites, [CHAT, CHAT2])
        self.assertEqual(self.order_row(order_no)["delivered_content"],
                         f"{CHAT}\tVIP 群\thttps://t.me/+invite1\n{CHAT2}\t资源群\thttps://t.me/+invite2")
        page = self.client.get(f"/checkout/{order_no}").get_data(as_text=True)
        self.assertIn("2 个群", page)
        self.assertIn("加入 VIP 群", page)
        self.assertIn("加入 资源群", page)
        self.assertIn("https://t.me/+invite2", page)
        self.assertNotIn("尝试次数过多", page)

    def test_big_bundle_warns_about_join_limit(self):
        chats = [f"-10055500000{i}" for i in range(telegram.JOIN_LIMIT_HINT_FROM)]
        self.set_chats("\n".join(chats))
        order_no = self.order_tg()
        with self.app.app_context():
            get_db().execute("UPDATE orders SET tg_user_id = '777' WHERE order_no = ?", (order_no,))
        self.pay(order_no, "TXBIG")
        fake = FakeTelegram()
        with patch.dict(TITLES, {chat: f"频道{i}" for i, chat in enumerate(chats)}):
            self.assertEqual(self.deliver(fake), 1)
        (message,) = fake.sent()
        self.assertIn("尝试次数过多", message["text"])
        self.assertEqual(len(message["reply_markup"]["inline_keyboard"]), len(chats))
        page = self.client.get(f"/checkout/{order_no}").get_data(as_text=True)
        self.assertIn("尝试次数过多", page)
        page = self.admin_client().get("/test-admin/products").get_data(as_text=True)
        self.assertIn(f"Telegram 入群 · {len(chats)} 个群", page)

    def test_bundle_failure_revokes_and_retries_whole_order(self):
        self.set_chats(f"{CHAT}\n{CHAT2}")
        order_no = self.order_tg()
        self.pay(order_no, "TXBF")
        fake = FakeTelegram(fail_chat=CHAT2)
        self.assertEqual(self.deliver(fake), 0)
        revoked = [params for method, params, _ in fake.calls if method == "revokeChatInviteLink"]
        self.assertEqual(revoked, [{"chat_id": CHAT, "invite_link": "https://t.me/+invite1"}])
        self.assertEqual(self.order_row(order_no)["delivered_content"], "")
        self.assertIn("not enough rights", self.order_row(order_no)["error_message"])
        self.assertEqual(self.deliver(FakeTelegram()), 1)
        self.assertEqual(len(telegram.parse_invites(self.order_row(order_no)["delivered_content"])), 2)

    def test_old_single_link_orders_still_display(self):
        self.assertEqual(telegram.parse_invites("https://t.me/+old"), [{"chat_id": "", "title": "", "url": "https://t.me/+old"}])
        self.assertEqual(telegram.parse_invites("群\thttps://t.me/+old"), [{"chat_id": "", "title": "群", "url": "https://t.me/+old"}])
        order_no = self.order_tg()
        self.pay(order_no, "TXO")
        with self.app.app_context():
            get_db().execute("UPDATE orders SET delivered_content = 'https://t.me/+old' WHERE order_no = ?", (order_no,))
        page = self.client.get(f"/checkout/{order_no}").get_data(as_text=True)
        self.assertIn('href="https://t.me/+old"', page)
        self.assertIn("打开 Telegram 加入群组", page)

    @staticmethod
    def start(update_id, user_id, payload=""):
        text = f"/start {payload}".strip()
        return {"update_id": update_id, "message": {
            "message_id": update_id, "text": text,
            "from": {"id": user_id, "first_name": "U"}, "chat": {"id": user_id, "type": "private"},
        }}

    def test_bot_sends_links_to_first_claimer_only(self):
        order_no = self.order_tg()
        claim = self.order_row(order_no)["tg_claim"]
        self.assertGreaterEqual(len(claim), 30)
        # 付款前就能关联：下单的浏览器在付款页能看到按钮，别的浏览器看不到
        page = self.client.get(f"/checkout/{order_no}").get_data(as_text=True)
        self.assertIn(f"https://t.me/join_bot?start={claim}", page)
        self.assertIn("用 Telegram 接收入群链接", page)
        self.assertNotIn(claim, self.app.test_client().get(f"/checkout/{order_no}").get_data(as_text=True))
        fake = FakeTelegram(updates=[self.start(10, 777, claim)])
        self.assertEqual(self.poll(fake), 1)
        self.assertIn("已关联订单", fake.sent()[0]["text"])
        self.assertEqual(self.order_row(order_no)["tg_user_id"], "777")

        # 到账、生成链接后机器人自动发过去
        self.pay(order_no, "TXBOT")
        fake = FakeTelegram()
        self.deliver(fake)
        (auto,) = fake.sent()
        self.assertEqual(auto["chat_id"], "777")
        self.assertIn("https://t.me/+invite1", auto["text"])
        page = self.client.get(f"/checkout/{order_no}").get_data(as_text=True)
        self.assertIn(f"https://t.me/join_bot?start={claim}", page)

        fake = FakeTelegram(updates=[self.start(11, 777, claim), self.start(12, 888, claim), self.start(13, 777, claim)])
        self.assertEqual(self.poll(fake), 3)
        first, other, again = fake.sent()
        self.assertEqual(first["chat_id"], "777")
        self.assertIn("https://t.me/+invite1", first["text"])
        self.assertEqual(first["reply_markup"]["inline_keyboard"], [[{"text": "加入 VIP 群", "url": "https://t.me/+invite1"}]])
        self.assertEqual(other["chat_id"], 888)
        self.assertIn("另一个 Telegram 账号", other["text"])
        self.assertNotIn("invite1", other["text"])
        self.assertIn("https://t.me/+invite1", again["text"])
        self.assertEqual(self.order_row(order_no)["tg_user_id"], "777")
        # 消息位置记住了，同一批不会再处理
        self.assertEqual(self.poll(fake), 0)

    def test_claim_before_link_is_ready_gets_link_later(self):
        order_no = self.order_tg()
        self.pay(order_no, "TXLATE")
        claim = self.order_row(order_no)["tg_claim"]
        page = self.client.get(f"/checkout/{order_no}").get_data(as_text=True)
        self.assertIn(f"?start={claim}", page)  # 链接还在生成时也能先去机器人那里等
        fake = FakeTelegram(updates=[self.start(20, 555, claim)])
        self.poll(fake)
        self.assertIn("正在生成", fake.sent()[0]["text"])
        fake = FakeTelegram()
        self.assertEqual(self.deliver(fake), 1)
        (message,) = fake.sent()
        self.assertEqual(message["chat_id"], "555")
        self.assertIn("https://t.me/+invite1", message["text"])

    def test_unknown_claim_and_plain_start(self):
        with self.app.app_context():
            get_db().execute(
                """INSERT INTO sites (domain, name, theme, kind, is_active, created_at, updated_at)
                   VALUES ('join.example', '入群', 'nightfall', 'telegram', 1, ?, ?)""", (utcnow(), utcnow()))
        fake = FakeTelegram(updates=[self.start(30, 1, "nope"), self.start(31, 1), {
            "update_id": 32, "message": {"text": "你好", "from": {"id": 1}, "chat": {"id": 1, "type": "private"}}}])
        self.poll(fake)
        unknown, plain, hello = fake.sent()
        self.assertIn("没有找到这个订单", unknown["text"])
        self.assertIn("选择要购买的套餐", plain["text"])  # 没带参数的 /start 和随便发的消息都回套餐列表
        self.assertIn("选择要购买的套餐", hello["text"])

    @staticmethod
    def tap(update_id, user_id, data):
        return {"update_id": update_id, "callback_query": {
            "id": f"cb{update_id}", "from": {"id": user_id, "first_name": "U"}, "data": data,
            "message": {"message_id": 1, "chat": {"id": user_id, "type": "private"}},
        }}

    def test_buy_inside_bot(self):
        with self.app.app_context():
            get_db().execute("UPDATE products SET description = '永久 VIP' WHERE id = ?", (self.tg_product,))
        fake = FakeTelegram(updates=[self.start(60, 777)])
        self.poll(fake)
        (menu,) = fake.sent()
        self.assertIn("VIP 群 — 10.00 USDT", menu["text"])
        self.assertIn("永久 VIP", menu["text"])
        buttons = [row[0] for row in menu["reply_markup"]["inline_keyboard"]]
        self.assertEqual(buttons[0]["callback_data"], f"buy:{self.tg_product}")
        self.assertEqual(buttons[-1]["callback_data"], "orders")

        fake = FakeTelegram(updates=[self.tap(61, 777, f"buy:{self.tg_product}")])
        self.poll(fake)
        self.assertIn("answerCallbackQuery", [method for method, _, _ in fake.calls])
        (choose,) = fake.sent()
        self.assertEqual(choose["reply_markup"]["inline_keyboard"][0][0],
                         {"text": "USDT · TRC20", "callback_data": f"pay:{self.tg_product}:usdt_trc20"})

        fake = FakeTelegram(updates=[self.tap(62, 777, f"pay:{self.tg_product}:usdt_trc20"),
                                     self.tap(63, 777, f"pay:{self.tg_product}:usdt_trc20")])
        self.poll(fake)
        orders = self.rows("SELECT * FROM orders WHERE product_id = ?", (self.tg_product,))
        self.assertEqual(len(orders), 1)  # 重复点不会重复下单
        order = orders[0]
        self.assertEqual((order["tg_user_id"], order["contact"], order["query_password_hash"]), ("777", "tg:777", ""))
        first, second = fake.sent()
        self.assertEqual(first, second)
        self.assertEqual((first["chat_id"], first["parse_mode"]), ("777", "HTML"))
        self.assertIn(f"<code>{crypto.units_to_text(order['crypto_amount'])}</code> USDT", first["text"])
        self.assertIn(order["crypto_address"], first["text"])

        # 网页付款页：机器人发的带领取码的地址能直接看，到账后的提示也对
        other = self.app.test_client()
        page = other.get(f"/checkout/{order['order_no']}?k={order['tg_claim']}", follow_redirects=True).get_data(as_text=True)
        self.assertIn("已关联 Telegram", page)
        self.assertNotIn('name="query_password"', page)
        self.assertEqual(other.get(f"/checkout/{order['order_no']}?k=wrong").status_code, 200)

        self.pay(order["order_no"], "TXBUY")
        fake = FakeTelegram()
        self.deliver(fake)
        (links,) = fake.sent()
        self.assertEqual(links["chat_id"], "777")
        self.assertIn("https://t.me/+invite1", links["text"])
        page = other.get(f"/checkout/{order['order_no']}").get_data(as_text=True)
        self.assertIn("https://t.me/+invite1", page)
        stranger = self.app.test_client().get(f"/checkout/{order['order_no']}").get_data(as_text=True)
        self.assertNotIn("invite1", stranger)
        self.assertIn("私聊发给你了", stranger)

        # 我的订单：重发链接；别人看不到
        fake = FakeTelegram(updates=[self.tap(64, 777, "orders"), {"update_id": 65, "message": {
            "text": "/orders", "from": {"id": 888}, "chat": {"id": 888, "type": "private"}}}])
        self.poll(fake)
        mine, theirs = fake.sent()
        self.assertIn("https://t.me/+invite1", mine["text"])
        self.assertIn("还没有订单", theirs["text"])

    def test_bot_hides_inactive_products(self):
        with self.app.app_context():
            get_db().execute("UPDATE products SET status = 'inactive' WHERE id = ?", (self.tg_product,))
        fake = FakeTelegram(updates=[self.start(70, 777), self.tap(71, 777, f"pay:{self.tg_product}:usdt_trc20")])
        self.poll(fake)
        empty, gone = fake.sent()
        self.assertIn("暂时没有可购买的套餐", empty["text"])
        self.assertIn("已下架", gone["text"])
        self.assertEqual(self.rows("SELECT * FROM orders"), [])

    def test_group_start_points_to_private_chat(self):
        group = {"id": int(CHAT), "title": "推广群", "type": "supergroup"}
        fake = FakeTelegram(updates=[
            {"update_id": 80, "message": {"text": "/start@join_bot", "from": {"id": 5}, "chat": group}},
            {"update_id": 81, "message": {"text": "/start@other_bot", "from": {"id": 5}, "chat": group}},
            {"update_id": 82, "message": {"text": "大家好", "from": {"id": 5}, "chat": group}},
        ])
        self.poll(fake)
        (reply,) = fake.sent()
        self.assertEqual(reply["chat_id"], int(CHAT))
        self.assertEqual(reply["reply_markup"]["inline_keyboard"][0][0]["url"], "https://t.me/join_bot?start=menu")

    def test_admin_sets_up_bot_commands(self):
        admin = self.admin_client()
        fake = FakeTelegram()
        with patch("urllib.request.urlopen", fake):
            page = admin.post("/test-admin/telegram", data={
                "action": "setup_bot", "csrf_token": self.token(admin, "/test-admin/telegram"),
            }, follow_redirects=True).get_data(as_text=True)
        self.assertIn("已设置机器人的菜单命令和简介", page)
        methods = {method: params for method, params, _ in fake.calls}
        self.assertEqual([c["command"] for c in methods["setMyCommands"]["commands"]], ["start", "orders"])
        self.assertIn("自助入群", methods["setMyDescription"]["description"])

    def bundle_paid_to(self, user_id):
        """套餐订单：已付款、链接已生成、绑定 user_id；买家用订单链接进了 VIP 群（没进资源群）。"""
        self.set_chats(f"{CHAT}\n{CHAT2}")
        order_no = self.order_tg()
        self.pay(order_no, f"TXR{user_id}")
        with self.app.app_context():
            get_db().execute("UPDATE orders SET tg_user_id = ? WHERE order_no = ?", (str(user_id), order_no))
        self.deliver(FakeTelegram())
        user = {"id": user_id, "first_name": "买家"}
        self.poll(FakeTelegram(updates=[{"update_id": 90, "chat_member": {
            "chat": {"id": int(CHAT), "title": "VIP 群", "type": "supergroup"}, "from": user, "date": 0,
            "old_chat_member": {"status": "left", "user": user}, "new_chat_member": {"status": "member", "user": user},
            "invite_link": {"invite_link": "https://t.me/+invite1", "name": f"订单 {order_no}", "member_limit": 1},
        }}]))
        return order_no

    def test_rejoin_is_off_by_default(self):
        order_no = self.bundle_paid_to(777)
        fake = FakeTelegram(updates=[self.tap(95, 777, "orders"), self.tap(96, 777, f"rejoin:{order_no}")])
        self.poll(fake)
        links, refused = fake.sent()
        self.assertNotIn("rejoin:", json.dumps(links["reply_markup"]))
        self.assertIn("暂不提供自助补发", refused["text"])
        self.assertNotIn("createChatInviteLink", [method for method, _, _ in fake.calls])

    def test_rejoin_once_after_leaving(self):
        self.app.config["TELEGRAM_REISSUE"] = True
        order_no = self.bundle_paid_to(777)
        self.assertEqual(telegram.parse_joins(self.order_row(order_no)["tg_joins"])[0]["chat_id"], CHAT)
        # 我的订单里有补发按钮
        fake = FakeTelegram(updates=[self.tap(91, 777, "orders")])
        self.poll(fake)
        self.assertEqual(fake.sent()[0]["reply_markup"]["inline_keyboard"][-1][0]["callback_data"], f"rejoin:{order_no}")

        fake = FakeTelegram(updates=[self.tap(92, 777, f"rejoin:{order_no}")], member_status="left")
        self.poll(fake)
        created = [params["chat_id"] for method, params, _ in fake.calls if method == "createChatInviteLink"]
        self.assertEqual(created, [CHAT])  # 只补发进过又退出的那个群
        revoked = [params["invite_link"] for method, params, _ in fake.calls if method == "revokeChatInviteLink"]
        self.assertEqual(revoked, ["https://t.me/+invite1"])
        (reply,) = fake.sent()
        self.assertIn("VIP 群：已补发新链接", reply["text"])
        self.assertIn("资源群：没有你用这个订单的链接进群的记录", reply["text"])
        self.assertEqual(reply["reply_markup"]["inline_keyboard"], [[{"text": "加入 VIP 群", "url": "https://t.me/+invite1"}]])
        order = self.order_row(order_no)
        self.assertEqual(order["delivered_content"],
                         f"{CHAT}\tVIP 群\thttps://t.me/+invite1\n{CHAT2}\t资源群\thttps://t.me/+invite2")
        self.assertEqual([item["chat_id"] for item in telegram.parse_reissues(order["tg_reissues"])], [CHAT])
        page = self.admin_client().get("/test-admin/orders").get_data(as_text=True)
        self.assertIn("退群补发：VIP 群", page)

        # 同一个群只补发一次
        fake = FakeTelegram(updates=[self.tap(93, 777, f"rejoin:{order_no}")], member_status="left")
        self.poll(fake)
        self.assertIn("VIP 群：已经补发过一次", fake.sent()[0]["text"])
        self.assertNotIn("createChatInviteLink", [method for method, _, _ in fake.calls])

    def test_rejoin_refused_when_still_in_group_kicked_or_not_owner(self):
        self.app.config["TELEGRAM_REISSUE"] = True
        order_no = self.bundle_paid_to(777)
        for status, text in (("member", "你还在群里"), ("administrator", "你还在群里"), ("kicked", "你已被移出")):
            fake = FakeTelegram(updates=[self.tap(100, 777, f"rejoin:{order_no}")], member_status=status)
            with self.app.app_context():
                telegram.set_state(telegram.OFFSET_KEY, "0")
            self.poll(fake)
            self.assertIn(f"VIP 群：{text}", fake.sent()[0]["text"])
            self.assertNotIn("createChatInviteLink", [method for method, _, _ in fake.calls])
        fake = FakeTelegram(updates=[self.tap(101, 888, f"rejoin:{order_no}")])
        self.poll(fake)
        self.assertIn("没有找到你的这个订单", fake.sent()[0]["text"])
        self.assertEqual(self.order_row(order_no)["tg_reissues"], "")

    def test_expired_order_cannot_be_claimed(self):
        order_no = self.order_tg()
        claim = self.order_row(order_no)["tg_claim"]
        with self.app.app_context():
            get_db().execute("UPDATE orders SET status = 'expired' WHERE order_no = ?", (order_no,))
        fake = FakeTelegram(updates=[self.start(40, 777, claim)])
        self.poll(fake)
        self.assertIn("已过期", fake.sent()[0]["text"])
        self.assertEqual(self.order_row(order_no)["tg_user_id"], "")

    def test_joins_through_order_links_are_recorded(self):
        order_no = self.order_tg()
        self.pay(order_no, "TXJ")
        self.deliver(FakeTelegram())
        with self.app.app_context():
            get_db().execute("UPDATE orders SET tg_user_id = '777' WHERE order_no = ?", (order_no,))

        def joined(update_id, user, link_name, old="left"):
            return {"update_id": update_id, "chat_member": {
                "chat": {"id": int(CHAT), "title": "VIP 群", "type": "supergroup"},
                "from": user, "date": 0,
                "old_chat_member": {"status": old, "user": user},
                "new_chat_member": {"status": "member", "user": user},
                "invite_link": {"invite_link": "https://t.me/+invite1", "name": link_name, "member_limit": 1},
            }}

        buyer = {"id": 777, "first_name": "买家", "username": "buyer"}
        other = {"id": 999, "first_name": "别人"}
        fake = FakeTelegram(updates=[
            joined(50, buyer, f"订单 {order_no}"),
            joined(51, other, f"订单 {order_no}"),
            joined(52, other, "群主链接"),            # 不是订单链接
            joined(53, buyer, f"订单 {order_no}", old="member"),  # 不是新进群
        ])
        self.poll(fake)
        self.assertEqual(fake.sent(), [])
        joins = telegram.parse_joins(self.order_row(order_no)["tg_joins"])
        self.assertEqual([(j["chat"], j["user_id"], j["name"]) for j in joins],
                         [("VIP 群", "777", "买家 @buyer"), ("VIP 群", "999", "别人")])
        page = self.admin_client().get("/test-admin/orders").get_data(as_text=True)
        self.assertIn("已绑定 Telegram 777", page)
        self.assertIn("进群：VIP 群 · 别人（999） 不是领取人", page)

    def test_bot_remembers_its_groups(self):
        group = {"id": int(CHAT), "title": "VIP 群", "type": "supergroup"}
        fake = FakeTelegram(updates=[
            {"update_id": 1, "message": {"text": "hi", "from": {"id": 5}, "chat": group}},
            {"update_id": 2, "my_chat_member": {"chat": {"id": int(CHAT2), "title": "资源群", "type": "supergroup"},
                                                "new_chat_member": {"status": "administrator"}}},
        ])
        self.assertEqual(self.poll(fake), 2)
        self.assertEqual(fake.sent(), [])  # 群消息不回复
        with self.app.app_context():
            self.assertEqual({chat["id"] for chat in telegram.recent_chats()}, {CHAT, CHAT2})
            self.assertEqual(telegram.get_state(telegram.OFFSET_KEY), "3")
        self.poll(FakeTelegram(updates=[{"update_id": 3, "my_chat_member": {
            "chat": {"id": int(CHAT2), "title": "资源群", "type": "supergroup"}, "new_chat_member": {"status": "left"}}}]))
        with self.app.app_context():
            self.assertEqual([chat["id"] for chat in telegram.recent_chats()], [CHAT])
            # 换机器人：旧机器人的群和消息位置作废
            telegram.set_token("987654321:" + "B" * 35)
            self.assertEqual((telegram.recent_chats(), telegram.get_state(telegram.OFFSET_KEY), telegram.bot_username()),
                             ([], "", ""))

    def test_poll_lease_single_holder(self):
        with self.app.app_context():
            self.assertTrue(telegram._hold_poll_lease("a"))
            self.assertTrue(telegram._hold_poll_lease("a"))
            self.assertFalse(telegram._hold_poll_lease("b"))
            get_db().execute("UPDATE app_state SET value = 'a@1.0' WHERE key = ?", (telegram.POLL_LEASE_KEY,))
            self.assertTrue(telegram._hold_poll_lease("b"))

    def test_network_errors_are_retried(self):
        fake = FakeTelegram()
        attempts = []

        def flaky(request, timeout):
            attempts.append(1)
            if len(attempts) < 3:
                raise ConnectionResetError(104, "Connection reset by peer")
            return fake(request, timeout)

        with self.app.app_context(), patch.object(telegram.time, "sleep", lambda s: None):
            self.assertEqual(telegram.get_me(opener=flaky)["username"], "join_bot")
            self.assertEqual(len(attempts), 3)
            attempts.clear()

            def down(request, timeout):
                attempts.append(1)
                raise ConnectionResetError(104, "Connection reset by peer")

            with self.assertRaises(telegram.TelegramError):
                telegram.get_me(opener=down)
            self.assertEqual(len(attempts), telegram.NETWORK_ATTEMPTS)
            # Telegram 明确返回的错误不重试
            attempts.clear()
            fail = FakeTelegram(fail=True)

            def counted(request, timeout):
                attempts.append(1)
                return fail(request, timeout)

            with self.assertRaises(telegram.TelegramError):
                telegram.create_invite(CHAT, "x", opener=counted)
            self.assertEqual(len(attempts), 1)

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

    def test_tails_both_ways(self):
        """10.00 → 10.01 → 9.99 → 10.02 …，和奇偶一起用时也只取本店那一半。"""
        self.execute("UPDATE products SET currency = 'USDT', price_cents = 1000 WHERE id = ?", (self.product,))
        self.use_parity("any")
        self.app.config.update(CRYPTO_AMOUNT_BOTH_WAYS=True, ORDER_MAX_PENDING_PER_IP=10, ORDER_MAX_PENDING_CARDS_PER_IP=10)
        orders = [self.place_order(self.app.test_client()) for _ in range(4)]  # 测试库存 4 张卡
        self.assertEqual([self.order_row(o)["crypto_amount"] for o in orders],
                         [10_000_000, 10_010_000, 9_990_000, 10_020_000])
        self.execute("DELETE FROM orders")
        self.execute("UPDATE cards SET status = 'available', order_id = NULL, reserved_until = NULL")
        self.use_parity("odd")
        orders = [self.place_order(self.app.test_client()) for _ in range(3)]
        self.assertEqual([self.order_row(o)["crypto_amount"] for o in orders], [10_010_000, 9_990_000, 10_030_000])

    def test_both_ways_never_goes_below_one_step(self):
        from app.crypto import _amount_candidates

        gen = _amount_candidates(20_000, 10_000, True)  # 0.02 USDT
        self.assertEqual([next(gen) for _ in range(5)], [20_000, 30_000, 10_000, 40_000, 50_000])

    def test_short_unpaid_hold_frees_amount_soon_after_expiry(self):
        from datetime import timedelta

        self.execute("UPDATE products SET currency = 'USDT', price_cents = 1000 WHERE id = ?", (self.product,))
        self.use_parity("any")
        self.app.config.update(CRYPTO_LATE_SCAN_MINUTES=20, CRYPTO_UNPAID_HOLD_MINUTES=20)
        first = self.place_order()
        self.backdate(first, created_ago=timedelta(minutes=35), expires_ago=timedelta(minutes=15))
        with self.app.app_context():
            from app.main import expire_stale_orders

            expire_stale_orders()
        # 过期 15 分钟：还在迟到窗口里，金额还占着
        second = self.place_order(self.app.test_client())
        self.assertEqual(self.order_row(second)["crypto_amount"], 10_010_000)
        # 过期超过 20 分钟：没付款的不再占着
        self.backdate(first, created_ago=timedelta(minutes=45), expires_ago=timedelta(minutes=25))
        third = self.place_order(self.app.test_client())
        self.assertEqual(self.order_row(third)["crypto_amount"], 10_000_000)
        # 占用时长短于迟到窗口时按窗口算
        self.app.config.update(CRYPTO_LATE_SCAN_MINUTES=60, CRYPTO_UNPAID_HOLD_MINUTES=5)
        with self.app.app_context():
            from app import crypto

            self.assertEqual(crypto.unpaid_hold(), timedelta(minutes=60))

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
