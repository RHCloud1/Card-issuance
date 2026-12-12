"""Telegram 入群商品：付款到账后，用机器人生成一条只能用一次的群邀请链接作为“卡密”发给买家。

- 机器人 token 在后台「Telegram」页面填写，存在 app_state 表里，不进代码和环境变量。
- 机器人要先拉进群（或频道）并设为管理员，打开「邀请用户 / Invite users via link」权限。
- 每个订单一条链接：member_limit=1，进一个人后链接失效，转发给别人也用不了；进群后就是普通成员，永久有效。
- 生成链接要访问 Telegram，不在数据库写锁里做：发货时订单先记为已付款（fulfilled，链接为空），
  付款后立即在后台线程里生成一次，之后扫描线程每轮重试还没拿到链接的订单。
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request

from flask import current_app

from .db import fetch_all, fetch_one, get_db, utcnow

DELIVERY_TYPES = {"cards": "卡密", "telegram": "Telegram 入群"}
TOKEN_KEY = "telegram_bot_token"
API_BASE = "https://api.telegram.org"
# 生成链接的租约：同一时间只有一个进程在生成，避免同一订单拿到两条链接。
DELIVER_LEASE_KEY = "telegram:deliver"
DELIVER_LEASE_SECONDS = 60
# 每轮最多处理的订单数，Telegram 不通时不至于拖住扫描线程太久。
DELIVER_BATCH = 20

_TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")
_TOKEN_IN_TEXT = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_CHAT_ID_RE = re.compile(r"^(-?\d{5,}|@[A-Za-z][A-Za-z0-9_]{4,})$")


class TelegramError(RuntimeError):
    pass


def scrub(text: str) -> str:
    """去掉错误信息里的 token（urllib 的异常会带上完整地址）。"""
    return _TOKEN_IN_TEXT.sub("bot<token>", str(text))


def is_valid_token(token: str) -> bool:
    return bool(_TOKEN_RE.match(token or ""))


def is_valid_chat_id(chat_id: str) -> bool:
    return bool(_CHAT_ID_RE.match(chat_id or ""))


# ---------------------------------------------------------------- token


def get_token() -> str:
    row = fetch_one("SELECT value FROM app_state WHERE key = ?", (TOKEN_KEY,))
    return row["value"] if row else ""


def set_token(token: str) -> None:
    get_db().execute(
        """INSERT INTO app_state (key, value) VALUES (?, ?)
           ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
        (TOKEN_KEY, token),
    )


def clear_token() -> None:
    get_db().execute("DELETE FROM app_state WHERE key = ?", (TOKEN_KEY,))


# ---------------------------------------------------------------- Bot API


def call(method: str, params: dict | None = None, *, token: str | None = None, opener=None):
    token = token if token is not None else get_token()
    if not token:
        raise TelegramError("还没有设置机器人 token。")
    request = urllib.request.Request(
        f"{API_BASE}/bot{token}/{method}",
        data=json.dumps(params or {}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "card-issuance/1.0"},
    )
    try:
        with (opener or urllib.request.urlopen)(request, timeout=15) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except Exception:
            raise TelegramError(scrub(f"Telegram 返回 HTTP {exc.code}")) from None
    except Exception as exc:
        raise TelegramError(scrub(f"连不上 Telegram：{exc}")) from None
    if not body.get("ok"):
        raise TelegramError(scrub(body.get("description") or "Telegram 返回错误"))
    return body.get("result")


def get_me(*, token: str | None = None, opener=None) -> dict:
    return call("getMe", token=token, opener=opener)


def check_chat(chat_id: str, *, opener=None) -> dict:
    """群是否存在、机器人是不是管理员、有没有邀请权限。"""
    info = {"chat_id": chat_id, "title": "", "ok": False, "problem": ""}
    try:
        me = get_me(opener=opener)
        chat = call("getChat", {"chat_id": chat_id}, opener=opener)
        info["title"] = chat.get("title") or chat.get("username") or ""
        member = call("getChatMember", {"chat_id": chat_id, "user_id": me["id"]}, opener=opener)
    except TelegramError as exc:
        info["problem"] = str(exc)
        return info
    status = member.get("status")
    if status == "creator" or (status == "administrator" and member.get("can_invite_users")):
        info["ok"] = True
    elif status == "administrator":
        info["problem"] = "机器人是管理员，但没有「邀请用户」权限。"
    else:
        info["problem"] = "机器人不是这个群的管理员。"
    return info


def recent_chats(*, opener=None) -> list[dict]:
    """从机器人最近 24 小时收到的更新里找出它所在的群，方便填群 ID（设置了 webhook 时用不了）。"""
    updates = call("getUpdates", {"allowed_updates": ["my_chat_member", "message", "channel_post"]},
                   opener=opener) or []
    chats: dict[str, dict] = {}
    for update in updates:
        for key in ("my_chat_member", "message", "channel_post"):
            chat = (update.get(key) or {}).get("chat")
            if chat and chat.get("type") in {"group", "supergroup", "channel"}:
                chats[str(chat["id"])] = {
                    "id": str(chat["id"]),
                    "title": chat.get("title") or "",
                    "type": chat.get("type"),
                }
    return list(chats.values())


def create_invite(chat_id: str, name: str, *, opener=None) -> str:
    result = call(
        "createChatInviteLink",
        {"chat_id": chat_id, "name": name[:32], "member_limit": 1},
        opener=opener,
    )
    link = (result or {}).get("invite_link", "")
    if not link.startswith("https://t.me/"):
        raise TelegramError("Telegram 没有返回邀请链接。")
    return link


# ---------------------------------------------------------------- 发货


def pending_orders(order_no: str | None = None):
    sql = """SELECT o.*, p.tg_chat_id FROM orders o
             LEFT JOIN products p ON p.id = o.product_id
             WHERE o.status = 'fulfilled' AND o.delivery_type = 'telegram' AND o.delivered_content = ''"""
    if order_no:
        return fetch_all(sql + " AND o.order_no = ?", (order_no.upper(),))
    return fetch_all(sql + f" ORDER BY o.id ASC LIMIT {DELIVER_BATCH}")


def _acquire_lease(force: bool) -> bool:
    db = get_db()
    now = time.time()
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute("SELECT value FROM app_state WHERE key = ?", (DELIVER_LEASE_KEY,)).fetchone()
        if not force and row and now - float(row["value"]) < DELIVER_LEASE_SECONDS:
            db.rollback()
            return False
        db.execute(
            """INSERT INTO app_state (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (DELIVER_LEASE_KEY, repr(now)),
        )
        db.commit()
        return True
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise


def _release_lease() -> None:
    get_db().execute("DELETE FROM app_state WHERE key = ?", (DELIVER_LEASE_KEY,))


def deliver_pending(order_no: str | None = None, *, force: bool = False, opener=None) -> int:
    """给已付款、还没拿到链接的入群订单生成链接，返回本次成功的数量。"""
    orders = pending_orders(order_no)
    if not orders or not _acquire_lease(force):
        return 0
    done = 0
    try:
        for order in orders:
            # 拿到租约前别的进程可能已经发过了
            current = fetch_one("SELECT delivered_content FROM orders WHERE id = ?", (order["id"],))
            if current["delivered_content"]:
                continue
            try:
                if not order["tg_chat_id"]:
                    raise TelegramError("商品没有设置群组。")
                link = create_invite(order["tg_chat_id"], f"订单 {order['order_no']}", opener=opener)
            except TelegramError as exc:
                get_db().execute(
                    "UPDATE orders SET error_message = ? WHERE id = ? AND delivered_content = ''",
                    (f"入群链接生成失败（系统会自动重试）：{exc}", order["id"]),
                )
                current_app.logger.warning("Telegram invite failed for %s: %s", order["order_no"], exc)
                continue
            get_db().execute(
                """UPDATE orders SET delivered_content = ?, error_message = '', completed_at = ?
                   WHERE id = ? AND delivered_content = ''""",
                (link, utcnow(), order["id"]),
            )
            done += 1
    finally:
        _release_lease()
    return done


_deliver_lock = threading.Lock()


def deliver_soon(app) -> None:
    """付款成功后立刻在后台线程里生成一次链接，不等下一轮扫描。"""
    if not _deliver_lock.acquire(blocking=False):
        return

    def run():
        try:
            with app.app_context():
                deliver_pending()
        except Exception:
            app.logger.exception("Telegram invite delivery failed")
        finally:
            _deliver_lock.release()

    try:
        threading.Thread(target=run, name="telegram-invite", daemon=True).start()
    except Exception:
        _deliver_lock.release()
        raise
