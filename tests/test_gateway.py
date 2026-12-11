"""易支付网关：面板（Xboard）跳转下单、验签、选网络、到账后回调。

面板一侧按 Xboard 自带 Epay 插件的 PHP 写法复刻：ksort 后拼 k=v&k=v（不去空值）再接密钥做 MD5。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import urllib.parse
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from app import crypto, gateway
from app.db import get_db
from app.main import create_app, fulfill_order, import_cards

from tests.test_crypto import BSC_ADDRESS, CryptoTestBase, iso

PID = "1001"
KEY = "test-epay-key-0123456789abcdef"
NOTIFY = "https://panel.test/api/v1/guest/payment/notify/EPay/uuid-1"
RETURN = "https://panel.test/#/order/T1"


def php_sign(params: dict, key: str = KEY) -> str:
    """Xboard Epay 插件：ksort + urldecode(http_build_query) + key，md5。"""
    items = sorted((k, str(v)) for k, v in params.items() if k not in {"sign", "sign_type"})
    return hashlib.md5(("&".join(f"{k}={v}" for k, v in items) + key).encode()).hexdigest()


def xboard_submit_params(trade_no="T1", money="25", **extra) -> dict:
    params = {"money": money, "name": trade_no, "notify_url": NOTIFY, "return_url": RETURN,
              "out_trade_no": trade_no, "pid": PID, **extra}
    params["sign"] = php_sign(params)
    params["sign_type"] = "MD5"
    return params


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class GatewayTests(CryptoTestBase):
    def setUp(self):
        self.epay_env = patch.dict(os.environ, {
            "EPAY_PID": PID, "EPAY_KEY": KEY, "EPAY_CNY_PER_USDT": "6.6", "EPAY_ROUND_TO": "0.1",
            "EPAY_PRICE_MAP": "25:3.5,70:10,130:16,240:30",
        })
        self.epay_env.start()
        self.addCleanup(self.epay_env.stop)
        # 回调在测试里手动触发，不起后台线程
        quiet = patch.object(gateway, "notify_soon", lambda app: None)
        quiet.start()
        self.addCleanup(quiet.stop)
        super().setUp()
        self.execute(
            "UPDATE payment_providers SET is_enabled = 1, config_json = ? WHERE code = 'usdt_bep20'",
            (json.dumps(dict(crypto.BSC_DEFAULT_CONFIG, address=BSC_ADDRESS)),),
        )

    # ------------------------------------------------------------ helpers

    def submit(self, client=None, **kw):
        client = client or self.client
        return client.get("/submit.php?" + urllib.parse.urlencode(xboard_submit_params(**kw)))

    def token_of(self, response):
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        return response.location.rstrip("/").rsplit("/", 1)[1]

    def choose(self, token, provider="usdt_trc20", client=None):
        client = client or self.client
        page = f"/gateway/{token}"
        response = client.post(f"{page}/pay", data={
            "payment_provider": provider, "csrf_token": self.token(client, page),
        })
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        return response.location.rsplit("/", 1)[1]

    def request_row(self, out_trade_no="T1"):
        return self.rows("SELECT * FROM gateway_requests WHERE out_trade_no = ?", (out_trade_no,))[0]

    def run_notify(self, body=b"success"):
        sent = []

        def opener(req, timeout):
            sent.append(req.full_url)
            return FakeResponse(body)

        with self.app.app_context():
            gateway.process_notifications(opener=opener)
        return sent

    # ------------------------------------------------------------ tests

    def test_disabled_without_key(self):
        with patch.dict(os.environ, {"EPAY_KEY": ""}):
            app = create_app()
        app.config.update(TESTING=True)
        self.assertEqual(app.test_client().get("/submit.php?" + urllib.parse.urlencode(xboard_submit_params())).status_code, 404)

    def test_signature_and_merchant_are_checked(self):
        params = xboard_submit_params()
        params["money"] = "1"  # 改金额后签名不对
        self.assertEqual(self.client.get("/submit.php?" + urllib.parse.urlencode(params)).status_code, 400)
        other = xboard_submit_params()
        other["pid"] = "9999"
        other["sign"] = php_sign(other)
        self.assertEqual(self.client.get("/submit.php?" + urllib.parse.urlencode(other)).status_code, 400)
        self.assertEqual(self.rows("SELECT * FROM gateway_requests"), [])

    def test_price_map_and_rate_fallback(self):
        token = self.token_of(self.submit())
        self.assertEqual(self.request_row()["usdt_cents"], 350)  # 25 元按价格表 3.5U
        # 同一订单再次提交：同一条请求；金额变了不接受
        self.assertEqual(self.token_of(self.submit()), token)
        self.assertEqual(self.submit(money="20").status_code, 400)
        # 价格表里没有的金额：15 / 6.6 = 2.27 -> 向上取到 2.3U
        self.token_of(self.submit(trade_no="T2", money="15"))
        self.assertEqual(self.request_row("T2")["usdt_cents"], 230)
        page = self.client.get(f"/gateway/{token}").get_data(as_text=True)
        self.assertIn("3.50 USDT", page)
        self.assertIn('value="usdt_trc20"', page)
        self.assertIn('value="usdt_bep20"', page)

    def test_paid_order_notifies_panel_with_valid_signature(self):
        token = self.token_of(self.submit())
        order_no = self.choose(token)
        order = self.order_row(order_no)
        self.assertEqual((order["crypto_amount"], order["amount_cents"]), (3_500_000, 2500))
        page = self.client.get(f"/checkout/{order_no}").get_data(as_text=True)
        self.assertIn("3.50", page)
        self.assertNotIn("取卡密码", page)
        self.scan(self.transfer(3_500_000, tx="TXPAID"))
        self.assertEqual(self.order_row(order_no)["status"], "fulfilled")
        req = self.request_row()
        self.assertEqual((req["status"], req["order_no"], req["notify_status"]), ("paid", order_no, "pending"))
        sent = self.run_notify()
        self.assertEqual(len(sent), 1)
        url = urllib.parse.urlsplit(sent[0])
        self.assertEqual(f"{url.scheme}://{url.netloc}{url.path}", NOTIFY)
        params = dict(urllib.parse.parse_qsl(url.query))
        # 面板一侧的校验：签名对，订单号对
        self.assertEqual(params["sign"], php_sign(params))
        self.assertEqual((params["out_trade_no"], params["trade_no"], params["trade_status"]), ("T1", order_no, "TRADE_SUCCESS"))
        self.assertEqual(self.request_row()["notify_status"], "done")
        page = self.client.get(f"/checkout/{order_no}").get_data(as_text=True)
        self.assertIn(RETURN, page)
        self.assertIn("返回面板", page)
        # 付过的请求再次提交：页面直接给返回链接
        self.assertIn("已经付款成功", self.client.get(f"/gateway/{token}").get_data(as_text=True))

    def test_notify_retries_then_fails(self):
        self.choose(self.token_of(self.submit()))
        self.scan(self.transfer(3_500_000))
        self.run_notify(b"fail")
        req = self.request_row()
        self.assertEqual((req["notify_status"], req["notify_attempts"]), ("pending", 1))
        self.assertGreater(req["next_notify_at"], iso(datetime.now(UTC)))
        self.assertEqual(self.run_notify(), [])  # 还没到重试时间
        self.execute("UPDATE gateway_requests SET notify_attempts = ?, next_notify_at = ?",
                     (len(gateway.NOTIFY_BACKOFF), iso(datetime.now(UTC) - timedelta(seconds=1))))
        self.run_notify(b"error")
        self.assertEqual(self.request_row()["notify_status"], "failed")
        # 后台“重发回调”
        with self.app.app_context():
            ok = gateway.process_notifications(force_id=self.request_row()["id"], opener=lambda r, timeout: FakeResponse(b"success"))
        self.assertEqual((ok, self.request_row()["notify_status"]), (1, "done"))

    def test_gateway_and_card_orders_share_unique_amounts(self):
        self.execute("UPDATE products SET currency = 'USDT', price_cents = 350 WHERE id = ?", (self.product,))
        card = self.order_row(self.place_order())
        panel = self.order_row(self.choose(self.token_of(self.submit()), client=self.app.test_client()))
        self.assertEqual((card["crypto_amount"], panel["crypto_amount"]), (3_500_000, 3_510_000))
        # 3.50 的入账只发给卡密订单，面板订单不受影响
        self.scan(self.transfer(3_500_000))
        self.assertEqual(self.order_row(card["order_no"])["status"], "fulfilled")
        self.assertEqual(self.order_row(panel["order_no"])["status"], "pending")

    def test_switching_network_voids_old_order_and_duplicate_payment_is_flagged(self):
        token = self.token_of(self.submit())
        first = self.choose(token, "usdt_trc20")
        self.assertEqual(self.choose(token, "usdt_trc20"), first)  # 同一网络：继续用原订单
        second = self.choose(token, "usdt_bep20")
        self.assertEqual(self.order_row(first)["status"], "expired")
        self.assertEqual(self.order_row(second)["crypto_address"], BSC_ADDRESS)
        with self.app.app_context():
            fulfill_order(order_no=second, provider_code="usdt_bep20", trade_no="BSC1",
                          amount_cents=2500, payload={}, admin_override=True)
            # 旧网络上也付了：记为异常，提醒退款，不再回调
            fulfill_order(order_no=first, provider_code="usdt_trc20", trade_no="TRON1",
                          amount_cents=2500, payload={}, admin_override=True)
        self.assertEqual(self.order_row(second)["status"], "fulfilled")
        dup = self.order_row(first)
        self.assertEqual(dup["status"], "abnormal")
        self.assertIn("重复付款", dup["error_message"])
        self.assertEqual(self.request_row()["order_no"], second)

    def test_late_payment_is_not_notified_automatically(self):
        order_no = self.choose(self.token_of(self.submit()))
        self.backdate(order_no, created_ago=timedelta(hours=2), expires_ago=timedelta(hours=1))
        self.scan(self.transfer(3_500_000))
        self.assertEqual(self.order_row(order_no)["status"], "abnormal")
        req = self.request_row()
        self.assertEqual((req["status"], req["notify_status"]), ("open", "none"))
        self.assertEqual(self.run_notify(), [])

    def test_no_network_tells_buyer_to_cancel(self):
        token = self.token_of(self.submit())
        self.execute("UPDATE payment_providers SET is_enabled = 0 WHERE code IN ('usdt_trc20', 'usdt_bep20')")
        page = self.client.get(f"/gateway/{token}").get_data(as_text=True)
        self.assertIn("暂时无法用 USDT 付款", page)
        self.assertIn("余额会自动退回", page)
        self.assertIn(RETURN, page)

    def test_gateway_product_is_hidden(self):
        self.choose(self.token_of(self.submit()))
        product = self.rows("SELECT * FROM products WHERE name = ?", (gateway.GATEWAY_PRODUCT_NAME,))[0]
        self.assertEqual(product["status"], "inactive")
        self.assertNotIn(gateway.GATEWAY_PRODUCT_NAME, self.client.get("/").get_data(as_text=True))
