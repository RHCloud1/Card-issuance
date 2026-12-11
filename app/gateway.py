"""易支付（EPay）兼容网关：让 Xboard 等面板用自带的“易支付”插件，通过本站的 USDT 通道收款。

流程
----
1. 面板把订单签名后跳到 ``/submit.php``（pid、out_trade_no、money、notify_url、return_url、sign）。
2. 本站验签，登记一条网关请求，买家在 ``/gateway/<token>`` 选择网络（TRC20 / BEP20）。
3. 按价格表把人民币金额换成 USDT，生成一张不发卡密的“面板付款”订单。它和卡密订单在同一张
   订单表里，唯一金额分配、链上匹配、迟到和人工补单的规则完全一样。
4. 订单付款成功后，带签名回调面板的 notify_url（返回 ``success`` 才算送达，失败按间隔重试），
   付款页提供返回面板的链接。

面板只校验签名、不核对金额，所以本站必须：只接受签名正确的请求；同一 out_trade_no 的金额
和回调地址不能改；只有收足钱的订单才回调。过期后才到账的付款不会自动回调（面板订单可能
已被取消），交给管理员在后台核实后“确认收款”。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from decimal import ROUND_UP, Decimal, InvalidOperation

from flask import abort, current_app, flash, redirect, render_template, request, url_for

from . import crypto
from .db import fetch_all, fetch_one, get_db, utcnow
from .security import authorize_order

GATEWAY_PRODUCT_NAME = "面板付款（网关内部商品，勿删）"
# 回调失败后的重试间隔（秒），用完后标记为失败，管理员可在后台重发。
NOTIFY_BACKOFF = [60, 300, 900, 3600, 3 * 3600, 6 * 3600, 12 * 3600, 24 * 3600]
_OUT_TRADE_NO = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
_notify_lock = threading.Lock()


# ---------------------------------------------------------------- 配置与签名


def load_config(env) -> dict:
    return {
        "EPAY_PID": env.get("EPAY_PID", "").strip(),
        "EPAY_KEY": env.get("EPAY_KEY", "").strip(),
        "EPAY_CNY_PER_USDT": env.get("EPAY_CNY_PER_USDT", "7.20").strip() or "7.20",
        "EPAY_ROUND_TO": env.get("EPAY_ROUND_TO", "0.1").strip() or "0.1",
        "EPAY_PRICE_MAP": env.get("EPAY_PRICE_MAP", "").strip(),
        "EPAY_ORDER_MINUTES": int(env.get("EPAY_ORDER_MINUTES", "60") or 60),
    }


def enabled() -> bool:
    cfg = current_app.config
    return bool(cfg["EPAY_PID"]) and len(cfg["EPAY_KEY"]) >= 16


def sign(params: dict, key: str) -> str:
    """易支付 MD5 签名：去掉 sign / sign_type 和空值，按键名排序拼成 k=v&k=v，末尾接密钥。"""
    items = sorted(
        (k, str(v)) for k, v in params.items()
        if k not in {"sign", "sign_type"} and v is not None and str(v) != ""
    )
    text = "&".join(f"{k}={v}" for k, v in items) + key
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def parse_price_map(text: str) -> dict[int, int]:
    """``25:3.5,70:10`` -> {人民币分: USDT 分}。面板金额正好等于某个套餐价时按表收。"""
    result: dict[int, int] = {}
    for part in re.split(r"[,，;\s]+", text or ""):
        if not part:
            continue
        cny, sep, usdt = part.partition(":")
        if not sep:
            raise ValueError(f"EPAY_PRICE_MAP 格式错误：{part}")
        result[_to_cents(cny)] = _to_cents(usdt)
    return result


def _to_cents(value: str) -> int:
    amount = Decimal(str(value).strip())
    if not amount.is_finite() or amount <= 0 or amount != amount.quantize(Decimal("0.01")):
        raise ValueError(f"金额必须是正数，最多两位小数：{value}")
    return int(amount * 100)


def usdt_cents_for(money_cents: int) -> int:
    """人民币金额（分）换成 USDT（分）：先查价格表，否则按汇率换算并向上取到 EPAY_ROUND_TO。"""
    cfg = current_app.config
    table = parse_price_map(cfg["EPAY_PRICE_MAP"])
    if money_cents in table:
        return table[money_cents]
    rate = Decimal(cfg["EPAY_CNY_PER_USDT"])
    step = Decimal(cfg["EPAY_ROUND_TO"])
    usdt = Decimal(money_cents) / 100 / rate
    rounded = (usdt / step).to_integral_value(rounding=ROUND_UP) * step
    return max(1, int((rounded * 100).to_integral_value(rounding=ROUND_UP)))


# ---------------------------------------------------------------- 内部商品


def gateway_product_id(db) -> int:
    """网关订单挂在一个下架的内部商品上（orders.product_id 不能为空），没有卡密。"""
    row = db.execute("SELECT id FROM products WHERE name = ?", (GATEWAY_PRODUCT_NAME,)).fetchone()
    if row:
        return int(row[0])
    now = utcnow()
    return int(db.execute(
        """INSERT INTO products (category_id, name, description, price_cents, currency, status,
               sort_order, buy_limit, created_at, updated_at)
           VALUES (NULL, ?, '面板通过易支付接口下单时使用，不在前台显示。', 0, 'CNY', 'inactive', 9999, 1, ?, ?)""",
        (GATEWAY_PRODUCT_NAME, now, now),
    ).lastrowid)


# ---------------------------------------------------------------- 付款成功与回调


def on_paid(db, order, trade_no: str, now: str) -> bool:
    """fulfill_order 在同一事务里调用：网关订单不发卡密，只记下要回调面板。

    同一笔面板订单已经由另一张网关订单付过（例如换网络后两边都付了），这笔记为异常，
    提醒管理员核实退款。返回 True 表示需要回调。
    """
    req = db.execute("SELECT * FROM gateway_requests WHERE id = ?", (order["gateway_request_id"],)).fetchone()
    if req and req["status"] == "paid" and req["order_no"] != order["order_no"]:
        db.execute(
            """UPDATE orders SET status = 'abnormal', payment_trade_no = ?, paid_at = COALESCE(paid_at, ?),
                   error_message = ? WHERE id = ?""",
            (trade_no, now, f"面板订单 {req['out_trade_no']} 已由订单 {req['order_no']} 付清，这笔可能是重复付款，请核实后退款。",
             order["id"]),
        )
        return False
    db.execute(
        """UPDATE orders SET status = 'fulfilled', payment_trade_no = ?, error_message = '',
               paid_at = ?, completed_at = ?
           WHERE id = ?""",
        (trade_no, now, now, order["id"]),
    )
    db.execute(
        """UPDATE gateway_requests
           SET status = 'paid', order_no = ?, notify_status = 'pending', next_notify_at = ?, updated_at = ?
           WHERE id = ?""",
        (order["order_no"], now, now, order["gateway_request_id"]),
    )
    return True


def notify_params(req) -> dict:
    params = {
        "pid": req["pid"],
        "trade_no": req["order_no"],
        "out_trade_no": req["out_trade_no"],
        "type": req["pay_type"] or "usdt",
        "name": req["name"],
        "money": req["money"],
        "trade_status": "TRADE_SUCCESS",
    }
    params["sign"] = sign(params, current_app.config["EPAY_KEY"])
    params["sign_type"] = "MD5"
    return params


def send_notify(req, *, opener=None) -> tuple[bool, str]:
    """GET 面板的 notify_url，返回体是 success 才算送达。"""
    query = urllib.parse.urlencode(notify_params(req))
    url = req["notify_url"] + ("&" if "?" in req["notify_url"] else "?") + query
    http = urllib.request.Request(url, headers={"User-Agent": "card-issuance-epay/1.0"})
    try:
        with (opener or urllib.request.urlopen)(http, timeout=15) as response:
            body = response.read(200).decode("utf-8", "replace").strip()
    except Exception as exc:  # 网络错误、4xx/5xx 都算失败，稍后重试
        return False, str(exc)[:200]
    return body.lower() == "success", body[:200]


def process_notifications(*, opener=None, force_id: int | None = None) -> int:
    """把到期的回调发出去（后台线程每轮调用一次；force_id 立即重发某一条）。返回成功条数。"""
    if not enabled():
        return 0
    now = datetime.now(UTC).replace(microsecond=0)
    if force_id is not None:
        rows = fetch_all("SELECT * FROM gateway_requests WHERE id = ? AND status = 'paid'", (force_id,))
    else:
        rows = fetch_all(
            """SELECT * FROM gateway_requests
               WHERE status = 'paid' AND notify_status = 'pending' AND next_notify_at <= ?
               ORDER BY next_notify_at LIMIT 20""",
            (now.isoformat(),),
        )
    done = 0
    db = get_db()
    for req in rows:
        ok, detail = send_notify(req, opener=opener)
        attempts = req["notify_attempts"] + 1
        stamp = datetime.now(UTC).replace(microsecond=0)
        if ok:
            status, next_at = "done", None
            done += 1
        elif attempts > len(NOTIFY_BACKOFF):
            status, next_at = "failed", None
        else:
            status, next_at = "pending", (stamp + timedelta(seconds=NOTIFY_BACKOFF[attempts - 1])).isoformat()
        db.execute(
            """UPDATE gateway_requests
               SET notify_status = ?, notify_attempts = ?, next_notify_at = ?, last_notify_result = ?,
                   notified_at = CASE WHEN ? = 'done' THEN ? ELSE notified_at END, updated_at = ?
               WHERE id = ?""",
            (status, attempts, next_at, detail, status, stamp.isoformat(), stamp.isoformat(), req["id"]),
        )
        if not ok:
            current_app.logger.warning("EPay notify %s failed (%s): %s", req["out_trade_no"], attempts, detail)
    return done


def notify_soon(app) -> None:
    """付款成功后立刻在后台线程里回调一次，不等下一轮扫描。"""
    if not _notify_lock.acquire(blocking=False):
        return

    def run():
        try:
            with app.app_context():
                process_notifications()
        except Exception:
            app.logger.exception("EPay notify failed")
        finally:
            _notify_lock.release()

    threading.Thread(target=run, name="epay-notify", daemon=True).start()


# ---------------------------------------------------------------- 路由


def register(app) -> None:
    @app.route("/submit.php", methods=["GET", "POST"])
    def epay_submit():
        if not enabled():
            abort(404)
        params = {k: v for k, v in (request.values.items())}
        if params.get("pid") != current_app.config["EPAY_PID"]:
            abort(400, "商户号错误")
        if not hmac.compare_digest(str(params.get("sign", "")).lower(), sign(params, current_app.config["EPAY_KEY"])):
            abort(400, "签名错误")
        out_trade_no = params.get("out_trade_no", "")
        notify_url = params.get("notify_url", "")
        return_url = params.get("return_url", "")
        if not _OUT_TRADE_NO.match(out_trade_no):
            abort(400, "订单号格式错误")
        if not notify_url.startswith(("https://", "http://")) or not return_url.startswith(("https://", "http://")):
            abort(400, "回调地址错误")
        try:
            money_cents = _to_cents(params.get("money", ""))
        except (ValueError, InvalidOperation):
            abort(400, "金额错误")
        db = get_db()
        now = utcnow()
        db.execute("BEGIN IMMEDIATE")
        try:
            req = db.execute(
                "SELECT * FROM gateway_requests WHERE pid = ? AND out_trade_no = ?",
                (params["pid"], out_trade_no),
            ).fetchone()
            if req and (req["money_cents"] != money_cents or req["notify_url"] != notify_url):
                db.rollback()
                abort(400, "订单信息与之前提交的不一致")
            if not req:
                usdt_cents = usdt_cents_for(money_cents)
                db.execute(
                    """INSERT INTO gateway_requests
                           (token, pid, out_trade_no, name, money, money_cents, usdt_cents, pay_type,
                            notify_url, return_url, status, notify_status, notify_attempts, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', 'none', 0, ?, ?)""",
                    (secrets.token_urlsafe(18), params["pid"], out_trade_no, params.get("name", "")[:120],
                     params["money"], money_cents, usdt_cents, params.get("type", "")[:20],
                     notify_url, return_url, now, now),
                )
                req = db.execute(
                    "SELECT * FROM gateway_requests WHERE pid = ? AND out_trade_no = ?",
                    (params["pid"], out_trade_no),
                ).fetchone()
            elif req["return_url"] != return_url:
                db.execute("UPDATE gateway_requests SET return_url = ?, updated_at = ? WHERE id = ?",
                           (return_url, now, req["id"]))
            db.commit()
        except Exception:
            if db.in_transaction:
                db.rollback()
            raise
        return redirect(url_for("epay_gateway", token=req["token"]))

    @app.get("/gateway/<token>")
    def epay_gateway(token: str):
        req = _request_or_404(token)
        pending = fetch_one(
            "SELECT * FROM orders WHERE gateway_request_id = ? AND status = 'pending' ORDER BY id DESC LIMIT 1",
            (req["id"],),
        )
        providers = crypto.enabled_crypto_providers()
        return render_template(
            "gateway.html", req=req, pending=pending, providers=providers,
            networks={p["code"]: crypto.network(p["provider_type"]) for p in providers},
            usdt=crypto.units_to_text(req["usdt_cents"] * 10_000),
        )

    @app.post("/gateway/<token>/pay")
    def epay_gateway_pay(token: str):
        req = _request_or_404(token)
        if req["status"] == "paid":
            return redirect(url_for("epay_gateway", token=token))
        provider_code = request.form.get("payment_provider", "")
        db = get_db()
        now = utcnow()
        try:
            db.execute("BEGIN IMMEDIATE")
            provider = db.execute(
                "SELECT * FROM payment_providers WHERE code = ? AND is_enabled = 1", (provider_code,)
            ).fetchone()
            if not crypto.is_crypto_provider(provider):
                raise ValueError("请选择可用的付款网络。")
            pending = db.execute(
                "SELECT * FROM orders WHERE gateway_request_id = ? AND status = 'pending' ORDER BY id DESC",
                (req["id"],),
            ).fetchall()
            for order in pending:
                if order["payment_provider"] == provider_code:
                    db.commit()
                    authorize_order(order["order_no"])
                    return redirect(url_for("checkout", order_no=order["order_no"]))
            # 换网络：旧的待付款订单作废（它的金额仍按冷却规则保留，迟到付款可人工处理）。
            for order in pending:
                db.execute("UPDATE orders SET status = 'expired', expires_at = ? WHERE id = ?", (now, order["id"]))
            try:
                cfg = crypto.parse_config(provider["config_json"], provider["provider_type"])
            except crypto.CryptoConfigError as exc:
                raise ValueError("该付款网络暂不可用，请选择其他网络。") from exc
            units = crypto.allocate_amount(db, provider_code, cfg, req["usdt_cents"], "USDT")
            order_no = secrets.token_hex(8).upper()
            expires_at = (datetime.now(UTC) + timedelta(minutes=current_app.config["EPAY_ORDER_MINUTES"])
                          ).replace(microsecond=0).isoformat()
            db.execute(
                """INSERT INTO orders
                       (order_no, product_id, product_name, quantity, contact, email, query_password_hash,
                        amount_cents, currency, status, payment_provider, crypto_amount, crypto_address,
                        client_ip, expires_at, created_at, gateway_request_id)
                   VALUES (?, ?, ?, 1, '', '', '', ?, 'CNY', 'pending', ?, ?, ?, ?, ?, ?, ?)""",
                (order_no, gateway_product_id(db), f"面板订单 {req['out_trade_no']}", req["money_cents"],
                 provider_code, units, cfg.address, request.remote_addr or "", expires_at, now, req["id"]),
            )
            db.commit()
        except ValueError as exc:
            if db.in_transaction:
                db.rollback()
            flash(str(exc), "error")
            return redirect(url_for("epay_gateway", token=token))
        except Exception:
            if db.in_transaction:
                db.rollback()
            raise
        authorize_order(order_no)
        return redirect(url_for("checkout", order_no=order_no))


def _request_or_404(token: str):
    if not enabled():
        abort(404)
    req = fetch_one("SELECT * FROM gateway_requests WHERE token = ?", (token,))
    if not req:
        abort(404)
    return req


def request_for_order(order):
    if not order or not order["gateway_request_id"]:
        return None
    return fetch_one("SELECT * FROM gateway_requests WHERE id = ?", (order["gateway_request_id"],))


def admin_rows(limit: int = 100):
    return fetch_all(
        "SELECT * FROM gateway_requests ORDER BY id DESC LIMIT ?", (limit,)
    )
