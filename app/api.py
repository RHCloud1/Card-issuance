"""给客户端 App 用的购买接口（JSON）。

- ``GET  /api/app/products``           在售商品、价格文字、每个商品能用的付款方式
- ``POST /api/app/orders``             下单，返回付款信息和查看凭证 token
- ``GET  /api/app/orders/<order_no>``  订单状态，付款成功后带卡密；凭证放在请求头 ``X-Order-Token``

下单、限额、唯一金额、到账匹配、发卡全部是网页那一套（main.create_order 等），这里只换成 JSON。
价格、币种和付款方式都由这里下发，后台改了，客户端不用更新：``pay.type`` 为 ``usdt`` 时客户端自己
显示地址和金额，为 ``page`` 时打开 ``pay.url``（以后接入的人民币通道走这种）。

不使用 Cookie，所以不需要 CSRF 令牌。只在默认站点上提供（sites.DEFAULT_SITE_ONLY），只卖发卡密的商品。
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from flask import current_app, jsonify, request, url_for
from itsdangerous import BadSignature, URLSafeSerializer

from . import crypto, sites
from .db import fetch_all, fetch_one, is_database_busy
from .formatting import format_money


def _reply(data=None, *, error: str = "", code: int = 200):
    body = {"status": "fail", "message": error} if error else {"status": "success", "data": data}
    response = jsonify(body)
    response.status_code = code
    response.headers["Cache-Control"] = "no-store"
    return response


def _signer() -> URLSafeSerializer:
    return URLSafeSerializer(current_app.config["SECRET_KEY"], salt="app-order")


def _token_matches(token: str, order_no: str) -> bool:
    try:
        return bool(token) and _signer().loads(token) == order_no
    except BadSignature:
        return False


def _method(provider) -> dict:
    if crypto.is_crypto_provider(provider):
        return {"code": provider["code"], "name": f"USDT · {crypto.network(provider['provider_type'])['short']}"}
    return {"code": provider["code"], "name": provider["name"]}


def _pay(order) -> dict | None:
    provider = fetch_one("SELECT * FROM payment_providers WHERE code = ?", (order["payment_provider"],))
    if provider and crypto.is_crypto_provider(provider) and order["crypto_amount"]:
        net = crypto.network(provider["provider_type"])
        return {
            "type": "usdt",
            "network": net["short"],
            "network_name": net["label"],
            "address": order["crypto_address"],
            "amount": crypto.units_to_text(order["crypto_amount"]),
        }
    return {"type": "page", "url": url_for("checkout", order_no=order["order_no"], _external=True)}


def _order(order) -> dict:
    data = {
        "order_no": order["order_no"],
        "product_name": order["product_name"],
        "amount": format_money(order["amount_cents"], order["currency"]),
        "status": order["status"],
        # 剩余秒数而不是到期时间：手机的时钟可能不准
        "seconds_left": max(0, int((datetime.fromisoformat(order["expires_at"]) - datetime.now(UTC)).total_seconds())),
    }
    if order["status"] == "pending":
        data["pay"] = _pay(order)
    elif order["status"] == "fulfilled":
        data["codes"] = order["delivered_content"].splitlines()
    return data


def register(app) -> None:
    from . import main as shop  # main 导入本模块，只能在注册时反过来导入

    def providers():
        return fetch_all(
            """SELECT * FROM payment_providers
               WHERE is_enabled = 1 AND (code != 'mock' OR ?) ORDER BY id ASC""",
            (app.config["ENABLE_MOCK_PAYMENTS"],),
        )

    @app.get("/api/app/products")
    def app_products():
        products = fetch_all(
            """SELECT p.*, SUM(CASE WHEN cards.status = 'available' THEN 1 ELSE 0 END) AS stock
               FROM products p
               JOIN categories c ON c.id = p.category_id AND c.is_active = 1
               LEFT JOIN cards ON cards.product_id = p.id
               WHERE p.status = 'active' AND p.delivery_type = 'cards' AND p.site_id IS NULL
               GROUP BY p.id
               ORDER BY c.sort_order ASC, c.id ASC, p.sort_order ASC, p.id DESC"""
        )
        enabled = providers()
        return _reply([
            {
                "id": product["id"],
                "name": product["name"],
                "description": product["description"],
                "price": format_money(product["price_cents"], product["currency"]),
                "in_stock": bool(product["stock"]),
                "methods": [_method(p) for p in enabled if shop.provider_accepts(p, product["currency"])],
            }
            for product in products
        ])

    @app.post("/api/app/orders")
    def app_create_order():
        product = fetch_one(
            "SELECT delivery_type FROM products WHERE id = ?", (request.form.get("product_id", 0, type=int),)
        )
        if not product or product["delivery_type"] != "cards":
            return _reply(error="商品不存在或已下架。", code=400)
        contact = shop.normalize_contact(request.form.get("contact", ""))
        try:
            order_no = shop.create_order(
                product_id=request.form.get("product_id", type=int),
                quantity=1,
                contact=contact,
                email=contact,
                query_password=request.form.get("query_password", "").strip(),
                provider_code=request.form.get("payment_provider", "").strip(),
                client_ip=shop.client_ip(),
                site_id=sites.current_site_id(),
            )
        except ValueError as exc:
            return _reply(error=str(exc), code=400)
        except sqlite3.OperationalError as exc:
            if not is_database_busy(exc):
                raise
            return _reply(error="系统繁忙，订单没有创建，请稍后再试。", code=503)
        order = shop.get_site_order_or_404(order_no)
        return _reply({**_order(order), "token": _signer().dumps(order_no)})

    @app.get("/api/app/orders/<order_no>")
    def app_order(order_no: str):
        order_no = order_no.upper()
        # 凭证不对和订单不存在是同一个回答，不能用来试探订单号
        order = None
        if _token_matches(request.headers.get("X-Order-Token", ""), order_no):
            order = fetch_one("SELECT * FROM orders WHERE order_no = ? AND site_id IS NULL", (order_no,))
        if not order:
            return _reply(error="订单不存在。", code=404)
        if order["status"] == "pending" and order["crypto_amount"]:
            crypto.request_background_scan(app, order["payment_provider"], min_interval=5)
        return _reply(_order(order))
