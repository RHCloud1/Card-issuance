"""多前端：一个后台、一个数据库挂多个域名的店面（站点）。

- 不建站点时和以前完全一样：所有域名都是“默认站点”，站名 / 配色 / 用语来自 .env
  （APP_NAME、SITE_THEME、SITE_KIND）。停用的站点，它的域名整站 404。
- 后台「站点」页可以加站点：一个域名一个站点，各自的站名、配色、用语。访问的域名对上哪个站点就显示哪个，
  对不上的（包括直接用 IP 访问）都算默认站点。
- 每个商品只属于一个站点（products.site_id，NULL = 默认站点），只在那个站点的域名上展示和购买。
  订单、工单记下站点；订单页和订单查询只认本站的订单，买家看不出几个站是一起的。
- ADMIN_HOST：设置后，后台只在这个域名上开放，其他域名访问后台路径一律 404；
  这个域名上除了后台也什么都不给，不会暴露后台地址。
- 收款（唯一金额、链上对账）、Telegram 机器人所有站点共用；易支付网关只在默认站点上。
"""

from __future__ import annotations

import re

from flask import current_app, g, request

from .db import fetch_all, fetch_one, get_db, utcnow

# 配色 -> （名称, 浏览器顶栏颜色）；配色本身在 style.css，图标在 static/sites/<配色>/
THEMES = {"": ("默认青绿", "#166c5d"), "nightfall": ("夜幕紫", "#6a3cff")}

# 前台用语
KINDS = {
    "cards": {
        "label": "卖卡密",
        "title": "自动发卡", "tagline": "选择商品，完成支付后自动展示卡密。",
        "secret": "卡密", "password": "取卡密码",
    },
    "telegram": {
        "label": "自助入群",
        "title": "自助入群", "tagline": "选择套餐，付款到账后自动发放专属入群链接，进群永久有效。",
        "secret": "入群链接", "password": "查询密码",
    },
}

# 只在默认站点上提供的接口（面板付款网关、客户端 App 的购买接口）
DEFAULT_SITE_ONLY = {
    "epay_submit", "epay_gateway", "epay_gateway_pay", "app_products", "app_create_order", "app_order",
}

_HOST_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


def normalize_theme(value: str | None) -> str:
    value = (value or "").strip().lower()
    return value if value in THEMES else ""


def normalize_kind(value: str | None) -> str:
    value = (value or "cards").strip().lower()
    return value if value in KINDS else "cards"


def normalize_host(value: str | None) -> str:
    """去掉端口和末尾的点，转小写。"""
    host = (value or "").strip().lower().rstrip(".")
    if host.startswith("["):  # IPv6 字面量
        return host.split("]")[0] + "]"
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def is_valid_domain(value: str) -> bool:
    return bool(_HOST_RE.match(value or ""))


# ---------------------------------------------------------------- 当前站点


def default_site() -> dict:
    config = current_app.config
    return {
        "id": None,
        "name": config["APP_NAME"],
        "domain": "",
        "theme": config.get("SITE_THEME", ""),
        "kind": config.get("SITE_KIND", "cards"),
    }


def site_for_host(host: str) -> dict:
    host = normalize_host(host)
    if host:
        row = fetch_one("SELECT * FROM sites WHERE domain = ?", (host,))
        if row:
            # 停用的站点：它的域名整站 404，不能退回去显示默认站点（会把两个站关联起来）
            site = {key: row[key] for key in ("id", "name", "domain", "theme", "kind")}
            site["active"] = bool(row["is_active"])
            return site
    return {**default_site(), "active": True}


def current_site() -> dict:
    if "site" not in g:
        g.site = site_for_host(request.host)
    return g.site


def current_site_id() -> int | None:
    return current_site()["id"]


def is_admin_host(host: str | None = None) -> bool:
    admin_host = current_app.config.get("ADMIN_HOST", "")
    return bool(admin_host) and normalize_host(host if host is not None else request.host) == admin_host


def words() -> dict:
    return KINDS[current_site()["kind"]]


def parse_guide_urls(value: str | None) -> dict[str, str]:
    """GUIDE_LINK_URLS：逗号分隔的「域名=网址」，默认站点写 default。格式不对的条目忽略。"""
    urls = {}
    for item in (value or "").split(","):
        host, _, url = item.strip().partition("=")
        host, url = normalize_host(host), url.strip()
        if host and url.startswith(("https://", "http://")):
            urls[host] = url
    return urls


def guide_link() -> dict | None:
    """首页的教程链接。站点没有单独配网址就不显示，不能退回默认站点的网址（会把两个站关联起来）。"""
    text = current_app.config.get("GUIDE_LINK_TEXT", "")
    url = current_app.config.get("GUIDE_LINK_URLS", {}).get(current_site()["domain"] or "default")
    return {"text": text, "url": url} if text and url else None


def theme_color() -> str:
    return THEMES[current_site()["theme"]][1]


def icon_path(filename: str) -> str:
    """当前站点配色的图标文件（static 下的相对路径）。"""
    theme = current_site()["theme"]
    return f"sites/{theme}/{filename}" if theme else filename


# ---------------------------------------------------------------- 后台


def public_url(site_id: int | None, path: str) -> str:
    """后台里指向某个站点前台页面的链接（后台可能在单独的域名上，不能用相对路径）。"""
    if site_id is not None:
        row = fetch_one("SELECT domain FROM sites WHERE id = ?", (site_id,))
        if row:
            return f"https://{row['domain']}{path}"
    return current_app.config["APP_BASE_URL"] + path


def all_sites():
    return fetch_all("SELECT * FROM sites ORDER BY id ASC")


def site_label(site_id: int | None) -> str:
    """后台列表里显示的站点名。"""
    labels = g.get("_site_labels")
    if labels is None:
        labels = {row["id"]: row["name"] for row in all_sites()}
        g._site_labels = labels
    if site_id is None:
        return "默认站点"
    return labels.get(site_id, f"站点 {site_id}")


def save_site(form, site_id: int | None = None) -> int:
    name = (form.get("name") or "").strip()
    domain = normalize_host(form.get("domain"))
    theme = normalize_theme(form.get("theme"))
    kind = normalize_kind(form.get("kind"))
    is_active = 1 if form.get("is_active", "1") == "1" else 0
    if not name:
        raise ValueError("站名不能为空。")
    if not is_valid_domain(domain):
        raise ValueError("域名格式不对，例如 shop.example.com（不要带 https:// 和路径）。")
    if domain == current_app.config.get("ADMIN_HOST"):
        raise ValueError("这个域名是后台专用域名（ADMIN_HOST），不能再当店面。")
    clash = fetch_one("SELECT id FROM sites WHERE domain = ? AND id IS NOT ?", (domain, site_id))
    if clash:
        raise ValueError("这个域名已经被其他站点使用。")
    db = get_db()
    now = utcnow()
    if site_id:
        db.execute(
            """UPDATE sites SET name = ?, domain = ?, theme = ?, kind = ?, is_active = ?, updated_at = ?
               WHERE id = ?""",
            (name, domain, theme, kind, is_active, now, site_id),
        )
        return site_id
    return int(db.execute(
        """INSERT INTO sites (name, domain, theme, kind, is_active, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (name, domain, theme, kind, is_active, now, now),
    ).lastrowid)


def delete_site(site_id: int) -> None:
    used = fetch_one("SELECT COUNT(*) AS n FROM products WHERE site_id = ?", (site_id,))["n"]
    if used:
        raise ValueError(f"还有 {used} 个商品属于这个站点，先把它们改到别的站点或删除，或者只停用站点。")
    get_db().execute("DELETE FROM sites WHERE id = ?", (site_id,))
