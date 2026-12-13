"""Telegram 入群商品：付款到账后，用机器人生成一条只能用一次的群邀请链接作为“卡密”发给买家。

- 机器人 token 在后台「Telegram」页面填写，存在 app_state 表里，不进代码和环境变量。
- 机器人要先拉进群（或频道）并设为管理员，打开「邀请用户 / Invite users via link」权限。
- 每个订单一条链接：member_limit=1，进一个人后链接失效，转发给别人也用不了；进群后就是普通成员，永久有效。
- 一个商品可以填多个群（套餐）：每个群各生成一条一次性链接，发货内容一行一条「群名<TAB>链接」。
- 生成链接要访问 Telegram，不在数据库写锁里做：发货时订单先记为已付款（fulfilled，链接为空），
  付款后立即在后台线程里生成一次，之后扫描线程每轮重试还没拿到链接的订单。
- 机器人私聊发链接：订单页的按钮打开 t.me/<机器人>?start=<订单领取码>，机器人把这个订单绑定到
  第一个来领取的 Telegram 账号。付款前就可以绑定：到账、链接生成后机器人自动把入群按钮发过去；
  已经有链接的直接发。
- 在机器人里买：/start 列出入群套餐 → 选付款网络 → 机器人直接下单（订单绑定这个 Telegram 账号，
  不要邮箱和查询密码），发金额、地址和付款页按钮；到账后自动发入群按钮。「我的订单」可重发链接。
- 进群记录：有人用订单链接进群时（chat_member 更新，链接名是「订单 <订单号>」），记在 orders.tg_joins。
- 退群补发（TELEGRAM_REISSUE=1 才开启，默认关）：买家在「我的订单」里点补发，确认是本人用订单链接进过群、现在已经退出（getChatMember = left），
  才给这个群重新生成一条链接；每个群最多补发一次（orders.tg_reissues）。被移出（kicked）的不补发。
  收消息用 getUpdates 长轮询，后台线程跑，数据库租约保证只有一个进程在收。
"""

from __future__ import annotations

import html
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request

from flask import current_app

from .db import fetch_all, fetch_one, get_db, utcnow
from .formatting import format_money

DELIVERY_TYPES = {"cards": "卡密", "telegram": "Telegram 入群"}
TOKEN_KEY = "telegram_bot_token"
API_BASE = "https://api.telegram.org"
NETWORK_ATTEMPTS = 3
# 生成链接的租约：同一时间只有一个进程在生成，避免同一订单拿到两条链接。
DELIVER_LEASE_KEY = "telegram:deliver"
DELIVER_LEASE_SECONDS = 60
# 每轮最多处理的订单数，Telegram 不通时不至于拖住扫描线程太久。
DELIVER_BATCH = 20
# 一个商品最多几个群
MAX_CHATS = 10
# Telegram 限制一个账号短时间内连续加入的群数，群多的套餐发链接时提醒买家
JOIN_LIMIT_HINT_FROM = 5
JOIN_LIMIT_HINT = "群比较多时 Telegram 会限制加入速度，如果提示「尝试次数过多，稍后再试」，过几分钟再点剩下的按钮，没用过的链接不会失效。"
# 收消息（长轮询）的租约：持有者每轮续期，超时没续期别的进程接手。
POLL_LEASE_KEY = "telegram:poll"
POLL_LEASE_SECONDS = 90
POLL_TIMEOUT = 25
OFFSET_KEY = "telegram:offset"
CHATS_KEY = "telegram:chats"
USERNAME_KEY = "telegram:username"
POLL_ERROR_KEY = "telegram:poll_error"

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


def parse_chat_ids(text: str) -> list[str]:
    """商品里的群 ID：换行、空格或逗号分隔，去重保序。"""
    seen: list[str] = []
    for part in re.split(r"[\s,，]+", text or ""):
        if part and part not in seen:
            seen.append(part)
    return seen


def new_claim() -> str:
    """订单领取码，放在 t.me/<机器人>?start= 后面（只能用字母数字 _ -，最长 64）。"""
    return secrets.token_urlsafe(24)


def parse_joins(content: str) -> list[dict]:
    """orders.tg_joins → [{at, chat, user_id, name, chat_id}]，一行一次进群（早期记录没有 chat_id）。"""
    joins = []
    for line in (content or "").splitlines():
        parts = line.split("\t")
        if len(parts) in (4, 5):
            joins.append(dict(zip(("at", "chat", "user_id", "name", "chat_id"), parts + [""])))
    return joins


def parse_reissues(content: str) -> list[dict]:
    """orders.tg_reissues → [{chat_id, title, at}]，一行一次补发。"""
    return [dict(zip(("chat_id", "title", "at"), line.split("\t")))
            for line in (content or "").splitlines() if line.count("\t") == 2]


def parse_invites(content: str) -> list[dict]:
    """发货内容 → [{chat_id, title, url}]，一行一条「群 ID<TAB>群名<TAB>链接」。

    早期订单是「群名<TAB>链接」或只有链接，没有群 ID（这些订单不能自动补发）。
    """
    invites = []
    for line in (content or "").splitlines():
        parts = [part.strip() for part in line.split("\t")]
        if not parts[-1]:
            continue
        chat_id, title = (parts[0], parts[1]) if len(parts) >= 3 else ("", parts[0] if len(parts) == 2 else "")
        invites.append({"chat_id": chat_id, "title": title, "url": parts[-1]})
    return invites


def format_invites(invites: list[dict]) -> str:
    return "\n".join(f"{invite['chat_id']}\t{invite['title']}\t{invite['url']}" for invite in invites)


# ---------------------------------------------------------------- token


def get_token() -> str:
    row = fetch_one("SELECT value FROM app_state WHERE key = ?", (TOKEN_KEY,))
    return row["value"] if row else ""


def get_state(key: str) -> str:
    row = fetch_one("SELECT value FROM app_state WHERE key = ?", (key,))
    return row["value"] if row else ""


def set_state(key: str, value: str) -> None:
    get_db().execute(
        """INSERT INTO app_state (key, value) VALUES (?, ?)
           ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
        (key, value),
    )


def _forget_bot() -> None:
    """换机器人后，旧机器人的消息位置、所在的群、用户名都作废。"""
    get_db().execute(
        "DELETE FROM app_state WHERE key IN (?, ?, ?, ?)",
        (OFFSET_KEY, CHATS_KEY, USERNAME_KEY, POLL_ERROR_KEY),
    )


def set_token(token: str, username: str = "") -> None:
    if token != get_token():
        _forget_bot()
    set_state(TOKEN_KEY, token)
    if username:
        set_state(USERNAME_KEY, username)


def clear_token() -> None:
    get_db().execute("DELETE FROM app_state WHERE key = ?", (TOKEN_KEY,))
    _forget_bot()


def bot_username() -> str:
    """订单页的「用 Telegram 接收入群链接」按钮用；没有 token 或还不知道用户名时返回空。"""
    return get_state(USERNAME_KEY) if get_token() else ""


# ---------------------------------------------------------------- Bot API


def call(method: str, params: dict | None = None, *, token: str | None = None, opener=None,
         timeout: float = 15):
    token = token if token is not None else get_token()
    if not token:
        raise TelegramError("还没有设置机器人 token。")
    request = urllib.request.Request(
        f"{API_BASE}/bot{token}/{method}",
        data=json.dumps(params or {}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "card-issuance/1.0"},
    )
    # 网络层的错误（连接被重置等，有的机房到 Telegram 时有发生）重试两次；Telegram 明确返回的错误不重试。
    for attempt in range(NETWORK_ATTEMPTS):
        try:
            with (opener or urllib.request.urlopen)(request, timeout=timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8"))
            except Exception:
                raise TelegramError(scrub(f"Telegram 返回 HTTP {exc.code}")) from None
            break
        except Exception as exc:
            if attempt == NETWORK_ATTEMPTS - 1:
                raise TelegramError(scrub(f"连不上 Telegram：{exc}")) from None
            time.sleep(0.5 * (attempt + 1))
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


def recent_chats() -> list[dict]:
    """机器人所在的群（收消息时记下来的），方便在后台复制群 ID。"""
    try:
        chats = json.loads(get_state(CHATS_KEY) or "{}")
    except ValueError:
        chats = {}
    return sorted(chats.values(), key=lambda chat: chat.get("seen", ""), reverse=True)


def _remember_chat(chat: dict, gone: bool = False) -> None:
    try:
        chats = json.loads(get_state(CHATS_KEY) or "{}")
    except ValueError:
        chats = {}
    key = str(chat["id"])
    if gone:
        chats.pop(key, None)
    else:
        chats[key] = {"id": key, "title": chat.get("title") or "", "type": chat.get("type"), "seen": utcnow()}
    set_state(CHATS_KEY, json.dumps(chats, ensure_ascii=False))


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


def create_invites(chat_ids: list[str], name: str, *, opener=None) -> str:
    """每个群一条一次性链接，返回发货内容（一行一条「群 ID<TAB>群名<TAB>链接」）。

    中途失败就把已经生成的撤销掉，下次重试整单重新生成。
    """
    invites: list[dict] = []
    created: list[tuple[str, str]] = []
    try:
        for chat_id in chat_ids:
            try:
                title = call("getChat", {"chat_id": chat_id}, opener=opener).get("title") or ""
            except TelegramError:
                title = ""
            link = create_invite(chat_id, name, opener=opener)
            created.append((chat_id, link))
            invites.append({"chat_id": chat_id, "title": " ".join(title.split()), "url": link})
    except TelegramError:
        for chat_id, link in created:
            try:
                call("revokeChatInviteLink", {"chat_id": chat_id, "invite_link": link}, opener=opener)
            except TelegramError:
                pass
        raise
    return format_invites(invites)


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
                chat_ids = parse_chat_ids(order["tg_chat_id"])
                if not chat_ids:
                    raise TelegramError("商品没有设置群组。")
                content = create_invites(chat_ids, f"订单 {order['order_no']}", opener=opener)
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
                (content, utcnow(), order["id"]),
            )
            done += 1
            # 买家已经在机器人里领取过（链接那时还没好）：现在私聊发过去
            order = fetch_one("SELECT * FROM orders WHERE id = ?", (order["id"],))
            if order["tg_user_id"]:
                try:
                    send_invites(order, opener=opener)
                except TelegramError as exc:
                    current_app.logger.warning("Telegram DM failed for %s: %s", order["order_no"], exc)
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


# ---------------------------------------------------------------- 机器人收消息


def send_message(chat_id, text: str, buttons: list[dict] | None = None, *, opener=None, html_text=False) -> None:
    params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if html_text:
        params["parse_mode"] = "HTML"
    if buttons:
        params["reply_markup"] = {"inline_keyboard": [[button] for button in buttons]}
    call("sendMessage", params, opener=opener)


def send_invites(order, *, opener=None, rejoin=False) -> None:
    """rejoin=True（「我的订单」里）：多一个「我退群了，重新获取链接」按钮。"""
    invites = parse_invites(order["delivered_content"])
    lines = [f"订单 {order['order_no']}（{order['product_name']}）的入群链接："]
    for index, invite in enumerate(invites, 1):
        lines.append(f"{index}. {invite['title'] or '入群链接'}：{invite['url']}")
    lines.append("每条链接只能用一次，请用当前这个 Telegram 账号点开，不要转发给别人。进群后永久有效。")
    if len(invites) >= JOIN_LIMIT_HINT_FROM:
        lines.append(JOIN_LIMIT_HINT)
    buttons = [{"text": f"加入 {invite['title']}" if invite["title"] else "加入群组", "url": invite["url"]}
               for invite in invites]
    if rejoin:
        lines.append("如果你退出了群，链接已经用过进不去了，点「我退群了，重新获取链接」，每个群可以补发一次。")
        buttons.append({"text": "我退群了，重新获取链接", "callback_data": f"rejoin:{order['order_no']}"})
    send_message(order["tg_user_id"], "\n".join(lines), buttons, opener=opener)


def rejoin(user: dict, chat_id, order_no: str, *, opener=None) -> None:
    """退群补发：本人用订单链接进过这个群、现在已经退出，且这个群还没补发过，才重新生成一条链接。"""
    user_id = str(user["id"])
    order = fetch_one(
        """SELECT * FROM orders WHERE order_no = ? AND tg_user_id = ? AND delivery_type = 'telegram'
             AND status = 'fulfilled' AND delivered_content != ''""",
        (order_no, user_id),
    )
    if not order:
        send_message(chat_id, "没有找到你的这个订单。", opener=opener)
        return
    invites = parse_invites(order["delivered_content"])
    joined = {join["chat_id"] for join in parse_joins(order["tg_joins"]) if join["user_id"] == user_id}
    reissued = {item["chat_id"] for item in parse_reissues(order["tg_reissues"])}
    notes, fresh, records = [], [], []
    for invite in invites:
        name = invite["title"] or invite["chat_id"] or "这个群"
        if not invite["chat_id"]:
            notes.append(f"{name}：早期订单不能自动补发，请提交售后工单。")
            continue
        if invite["chat_id"] in reissued:
            notes.append(f"{name}：已经补发过一次，不能再补发，请提交售后工单。")
            continue
        if invite["chat_id"] not in joined:
            notes.append(f"{name}：没有你用这个订单的链接进群的记录，不能自动补发。")
            continue
        try:
            member = call("getChatMember", {"chat_id": invite["chat_id"], "user_id": int(user_id)}, opener=opener)
        except TelegramError as exc:
            notes.append(f"{name}：暂时查不到你的入群状态（{exc}），请稍后再试。")
            continue
        status = member.get("status")
        if status == "kicked":
            notes.append(f"{name}：你已被移出这个群，不能自动补发，请提交售后工单。")
            continue
        if status != "left" and not (status == "restricted" and not member.get("is_member")):
            notes.append(f"{name}：你还在群里，不需要补发。")
            continue
        try:
            link = create_invite(invite["chat_id"], f"订单 {order['order_no']}", opener=opener)
        except TelegramError as exc:
            notes.append(f"{name}：生成链接失败（{exc}），请稍后再试。")
            continue
        try:
            call("revokeChatInviteLink", {"chat_id": invite["chat_id"], "invite_link": invite["url"]}, opener=opener)
        except TelegramError:
            pass
        invite["url"] = link
        fresh.append(invite)
        records.append(f"{invite['chat_id']}\t{invite['title']}\t{utcnow()}")
        notes.append(f"{name}：已补发新链接（这个群以后不能再补发）。")
    if records:
        get_db().execute(
            """UPDATE orders SET delivered_content = ?,
                   tg_reissues = CASE WHEN tg_reissues = '' THEN ? ELSE tg_reissues || char(10) || ? END
               WHERE id = ?""",
            (format_invites(invites), "\n".join(records), "\n".join(records), order["id"]),
        )
    buttons = [{"text": f"加入 {invite['title']}" if invite["title"] else "加入群组", "url": invite["url"]}
               for invite in fresh]
    send_message(chat_id, f"订单 {order['order_no']} 补发结果：\n" + "\n".join(notes), buttons, opener=opener)


def handle_start(user: dict, chat_id, payload: str, *, opener=None) -> None:
    if not payload or payload == "menu":
        send_menu(chat_id, opener=opener)
        return
    order = fetch_one(
        "SELECT * FROM orders WHERE tg_claim = ? AND delivery_type = 'telegram'", (payload[:64],)
    )
    if not order:
        send_message(chat_id, "没有找到这个订单。请回到网站订单页，重新点「用 Telegram 接收入群链接」。", opener=opener)
        return
    if order["status"] not in {"pending", "fulfilled"}:
        send_message(chat_id, f"订单 {order['order_no']} 已过期或状态异常，请回到网站查看订单，或重新下单。",
                     opener=opener)
        return
    # 先绑定再看链接，和生成链接那边的顺序相反，两边并发时至少有一边会发出去。
    user_id = str(user["id"])
    get_db().execute(
        "UPDATE orders SET tg_user_id = ? WHERE id = ? AND tg_user_id = ''", (user_id, order["id"])
    )
    order = fetch_one("SELECT * FROM orders WHERE id = ?", (order["id"],))
    if order["tg_user_id"] != user_id:
        send_message(chat_id, f"订单 {order['order_no']} 已经由另一个 Telegram 账号领取过了。"
                     "如果不是你本人操作，请在网站提交售后工单并附上订单号。", opener=opener)
        return
    if order["status"] == "pending":
        send_message(chat_id, f"已关联订单 {order['order_no']}（{order['product_name']}）。\n"
                     "请在网页上完成付款，到账后我会自动把入群按钮发到这里，不用一直开着网页。", opener=opener)
    elif order["delivered_content"]:
        send_invites(order, opener=opener)
    else:
        send_message(chat_id, f"订单 {order['order_no']} 已到账，入群链接正在生成，好了会马上发到这里。",
                     opener=opener)
        deliver_soon(current_app._get_current_object())


def record_join(update: dict) -> None:
    """有人通过订单的一次性链接进群：记下是谁、进了哪个群。"""
    name = ((update.get("invite_link") or {}).get("name") or "")
    new, old = update.get("new_chat_member") or {}, update.get("old_chat_member") or {}
    if not name.startswith("订单 ") or new.get("status") not in {"member", "restricted"} \
            or old.get("status") not in {"left", "kicked"}:
        return
    user = new.get("user") or {}
    display = " ".join(filter(None, [user.get("first_name"), user.get("last_name")]))
    if user.get("username"):
        display += f" @{user['username']}"
    chat = update.get("chat") or {}
    line = "\t".join(" ".join(str(part).split())
                     for part in (utcnow(), chat.get("title") or "", user.get("id", ""), display, chat.get("id", "")))
    get_db().execute(
        """UPDATE orders SET tg_joins = CASE WHEN tg_joins = '' THEN ? ELSE tg_joins || char(10) || ? END
           WHERE order_no = ? AND delivery_type = 'telegram'""",
        (line, line, name[3:].strip()),
    )


# ---------------------------------------------------------------- 机器人里购买

MENU_TEXT = "选择要购买的套餐，付 USDT 后机器人自动发入群链接，进群永久有效："
BOT_COMMANDS = [
    {"command": "start", "description": "购买入群套餐"},
    {"command": "orders", "description": "我的订单 / 重新获取入群链接"},
]
BOT_DESCRIPTION = "自助入群：选择套餐 → USDT 付款 → 自动发放专属入群链接，进群永久有效。点下方「开始」。"
BOT_SHORT_DESCRIPTION = "自助入群：选套餐、付 USDT，自动发专属入群链接。"


def setup_bot(*, opener=None) -> None:
    """设置机器人的菜单命令、简介（打开机器人时看到的介绍）和资料页简介。"""
    call("setMyCommands", {"commands": BOT_COMMANDS}, opener=opener)
    call("setMyDescription", {"description": BOT_DESCRIPTION}, opener=opener)
    call("setMyShortDescription", {"short_description": BOT_SHORT_DESCRIPTION}, opener=opener)


def bot_products():
    return fetch_all(
        """SELECT p.* FROM products p LEFT JOIN sites s ON s.id = p.site_id
           WHERE p.delivery_type = 'telegram' AND p.status = 'active' AND p.tg_chat_id != ''
             AND (p.site_id IS NULL OR s.is_active = 1)
           ORDER BY p.sort_order ASC, p.id ASC"""
    )


def send_menu(chat_id, *, opener=None) -> None:
    products = bot_products()
    if not products:
        send_message(chat_id, "暂时没有可购买的套餐，请稍后再来。", opener=opener)
        return
    lines = [MENU_TEXT, ""]
    for product in products:
        lines.append(f"• {product['name']} — {format_money(product['price_cents'], product['currency'])}")
        if product["description"]:
            lines.append(f"  {product['description']}")
    buttons = [{"text": f"{product['name']} · {format_money(product['price_cents'], product['currency'])}",
                "callback_data": f"buy:{product['id']}"} for product in products]
    buttons.append({"text": "我的订单", "callback_data": "orders"})
    send_message(chat_id, "\n".join(lines), buttons, opener=opener)


def _payment_providers(product):
    from . import crypto  # 避免循环导入
    from .main import provider_accepts

    return [provider for provider in crypto.enabled_crypto_providers()
            if provider_accepts(provider, product["currency"])]


def choose_payment(chat_id, product_id: int, *, opener=None) -> None:
    product = next((row for row in bot_products() if row["id"] == product_id), None)
    if not product:
        send_message(chat_id, "这个套餐已下架，请重新选择。", [{"text": "返回套餐列表", "callback_data": "menu"}],
                     opener=opener)
        return
    providers = _payment_providers(product)
    if not providers:
        send_message(chat_id, "暂时没有可用的付款方式，请稍后再试。", opener=opener)
        return
    from . import crypto

    text = f"{product['name']}\n价格：{format_money(product['price_cents'], product['currency'])}"
    if product["description"]:
        text += f"\n{product['description']}"
    text += "\n\n选择付款网络（转账时网络必须选对）："
    buttons = [{"text": f"USDT · {crypto.network(provider['provider_type'])['short']}",
                "callback_data": f"pay:{product_id}:{provider['code']}"} for provider in providers]
    buttons.append({"text": "返回套餐列表", "callback_data": "menu"})
    send_message(chat_id, text, buttons, opener=opener)


def checkout_url(order) -> str:
    from . import sites

    return sites.public_url(order["site_id"], f"/checkout/{order['order_no']}?k={order['tg_claim']}")


def send_payment(order, *, opener=None) -> None:
    from . import crypto
    from datetime import UTC, datetime

    provider = fetch_one("SELECT * FROM payment_providers WHERE code = ?", (order["payment_provider"],))
    net = crypto.network(provider["provider_type"]) if provider else {"label": order["payment_provider"]}
    minutes = max(0, int((datetime.fromisoformat(order["expires_at"]) - datetime.now(UTC)).total_seconds() // 60))
    amount = crypto.units_to_text(order["crypto_amount"]) if order["crypto_amount"] else ""
    esc = html.escape
    text = (
        f"订单 <code>{esc(order['order_no'])}</code>：{esc(order['product_name'])}\n\n"
        f"请在 {minutes} 分钟内转账，金额必须<b>精确等于</b>：\n<code>{esc(amount)}</code> USDT\n\n"
        f"网络：<b>{esc(net['label'])}</b>（选错网络不会到账）\n"
        f"收款地址（点一下复制）：\n<code>{esc(order['crypto_address'])}</code>\n\n"
        "到账后我会自动把入群按钮发到这里，不用一直开着付款页。"
    )
    buttons = []
    url = checkout_url(order)
    if url.startswith("https://"):
        buttons.append({"text": "打开付款页（二维码）", "url": url})
    send_message(order["tg_user_id"], text, buttons, opener=opener, html_text=True)


def buy(user: dict, chat_id, product_id: int, provider_code: str, *, opener=None) -> None:
    from .main import create_order

    user_id = str(user["id"])
    # 同一个人、同一个套餐、同一个网络还有没过期的待付款订单就接着用，不重复占金额
    order = fetch_one(
        """SELECT * FROM orders WHERE tg_user_id = ? AND product_id = ? AND payment_provider = ?
             AND status = 'pending' AND expires_at > ? ORDER BY id DESC LIMIT 1""",
        (user_id, product_id, provider_code, utcnow()),
    )
    if not order:
        product = next((row for row in bot_products() if row["id"] == product_id), None)
        if not product:
            send_message(chat_id, "这个套餐已下架，请重新选择。", [{"text": "返回套餐列表", "callback_data": "menu"}],
                         opener=opener)
            return
        try:
            order_no = create_order(product_id=product_id, quantity=1, contact="", email="", query_password="",
                                    provider_code=provider_code, site_id=product["site_id"], tg_user_id=user_id)
        except ValueError as exc:
            send_message(chat_id, f"下单失败：{exc}", opener=opener)
            return
        order = fetch_one("SELECT * FROM orders WHERE order_no = ?", (order_no,))
    send_payment(order, opener=opener)


def send_orders(user: dict, chat_id, *, opener=None) -> None:
    orders = fetch_all(
        """SELECT * FROM orders WHERE tg_user_id = ? AND delivery_type = 'telegram'
             AND (status = 'fulfilled' OR (status = 'pending' AND expires_at > ?))
           ORDER BY id DESC LIMIT 5""",
        (str(user["id"]), utcnow()),
    )
    if not orders:
        send_message(chat_id, "你还没有订单。", [{"text": "去购买", "callback_data": "menu"}], opener=opener)
        return
    for order in reversed(orders):
        if order["status"] == "pending":
            send_payment(order, opener=opener)
        elif order["delivered_content"]:
            send_invites(order, opener=opener, rejoin=bool(current_app.config.get("TELEGRAM_REISSUE")))
        else:
            send_message(chat_id, f"订单 {order['order_no']} 已到账，入群链接正在生成，好了会马上发到这里。",
                         opener=opener)


def handle_callback(query: dict, *, opener=None) -> None:
    try:
        call("answerCallbackQuery", {"callback_query_id": query["id"]}, opener=opener)
    except TelegramError:
        pass
    chat = (query.get("message") or {}).get("chat") or {}
    if chat.get("type") != "private":
        return
    data = query.get("data") or ""
    user = query["from"]
    if data == "menu":
        send_menu(chat["id"], opener=opener)
    elif data == "orders":
        send_orders(user, chat["id"], opener=opener)
    elif data.startswith("rejoin:"):
        if current_app.config.get("TELEGRAM_REISSUE"):
            rejoin(user, chat["id"], data[7:], opener=opener)
        else:
            send_message(chat["id"], "暂不提供自助补发。退群后需要重新进群的，请联系客服。", opener=opener)
    elif data.startswith("buy:") and data[4:].isdigit():
        choose_payment(chat["id"], int(data[4:]), opener=opener)
    elif data.startswith("pay:"):
        _, product_id, provider_code = (data.split(":", 2) + ["", ""])[:3]
        if product_id.isdigit():
            buy(user, chat["id"], int(product_id), provider_code, opener=opener)


def _command(text: str) -> tuple[str, str]:
    """「/start@机器人 参数」→ ("/start", "参数")；@ 的不是本机器人时命令为空。"""
    head, _, rest = text.strip().partition(" ")
    command, _, mention = head.partition("@")
    if mention and mention.lower() != get_state(USERNAME_KEY).lower():
        return "", ""
    return command.lower(), rest.strip()


def handle_update(update: dict, *, opener=None) -> None:
    if update.get("chat_member"):
        record_join(update["chat_member"])
        return
    if update.get("callback_query"):
        handle_callback(update["callback_query"], opener=opener)
        return
    member = update.get("my_chat_member")
    if member:
        status = (member.get("new_chat_member") or {}).get("status")
        if member["chat"].get("type") in {"group", "supergroup", "channel"}:
            _remember_chat(member["chat"], gone=status in {"left", "kicked"})
        return
    message = update.get("message") or update.get("channel_post")
    if not message:
        return
    chat = message.get("chat") or {}
    command, payload = _command(message.get("text") or "")
    if chat.get("type") in {"group", "supergroup", "channel"}:
        _remember_chat(chat)
        if command in {"/start", "/buy"} and get_state(USERNAME_KEY):
            # 推广群里有人发 /start：引导去私聊（群里不下单，订单要绑定个人账号）
            send_message(chat["id"], "点下面的按钮私聊我，选择套餐购买：",
                         [{"text": "购买入群", "url": f"https://t.me/{get_state(USERNAME_KEY)}?start=menu"}],
                         opener=opener)
        return
    if chat.get("type") != "private" or not message.get("from"):
        return
    if command == "/orders":
        send_orders(message["from"], chat["id"], opener=opener)
    elif command == "/start":
        handle_start(message["from"], chat["id"], payload, opener=opener)
    else:
        send_menu(chat["id"], opener=opener)


def poll_once(*, timeout: int = 0, opener=None) -> int:
    """取一批新消息处理掉，返回处理条数。消息位置存在 app_state 里，换进程也不会重复处理。"""
    if not get_state(USERNAME_KEY):
        set_state(USERNAME_KEY, get_me(opener=opener).get("username") or "")
    offset = int(get_state(OFFSET_KEY) or 0)
    updates = call(
        "getUpdates",
        {"offset": offset, "timeout": timeout, "allowed_updates": ["message", "channel_post", "my_chat_member", "chat_member", "callback_query"]},
        opener=opener, timeout=timeout + 15,
    ) or []
    for update in updates:
        try:
            handle_update(update, opener=opener)
        except Exception:  # 一条消息出错不能卡住后面的
            current_app.logger.exception("Telegram update %s failed", update.get("update_id"))
        set_state(OFFSET_KEY, str(update["update_id"] + 1))
    set_state(POLL_ERROR_KEY, "")
    return len(updates)


def _hold_poll_lease(owner: str) -> bool:
    db = get_db()
    now = time.time()
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute("SELECT value FROM app_state WHERE key = ?", (POLL_LEASE_KEY,)).fetchone()
        if row:
            holder, _, stamp = row["value"].rpartition("@")
            if holder != owner and now - float(stamp or 0) < POLL_LEASE_SECONDS:
                db.rollback()
                return False
        db.execute(
            """INSERT INTO app_state (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (POLL_LEASE_KEY, f"{owner}@{now!r}"),
        )
        db.commit()
        return True
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise


def start_poller(app) -> None:
    """每个 worker 起一个守护线程，拿到租约的那个负责收消息。"""
    if getattr(app, "_telegram_poller_started", False):
        return
    app._telegram_poller_started = True
    owner = f"{os.getpid()}-{secrets.token_hex(4)}"

    def loop():
        failures = 0
        while True:
            wait = 20
            try:
                with app.app_context():
                    if get_token() and _hold_poll_lease(owner):
                        poll_once(timeout=POLL_TIMEOUT)
                        failures, wait = 0, 0
            except TelegramError as exc:
                # 常见：同一个机器人在别处也在收消息（Conflict），或设置了 webhook
                failures += 1
                wait = min(300, 15 * 2 ** min(failures, 5))
                try:
                    with app.app_context():
                        set_state(POLL_ERROR_KEY, f"{utcnow()} {exc}")
                except Exception:
                    pass
                app.logger.warning("Telegram polling failed: %s", exc)
            except Exception:
                wait = 30
                app.logger.exception("Telegram polling iteration failed")
            if wait:
                time.sleep(wait)

    threading.Thread(target=loop, name="telegram-poller", daemon=True).start()
