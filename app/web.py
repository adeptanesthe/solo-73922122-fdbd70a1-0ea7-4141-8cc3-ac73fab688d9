"""Flask 路由：网页表单 + 同功能的 JSON API（自测脚本走 API）。"""
from __future__ import annotations

from flask import (Blueprint, Flask, abort, flash, jsonify, redirect,
                   render_template, request, url_for)

from . import queries, services
from .db import init_db, write_tx
from .errors import ServiceError

api = Blueprint("api", __name__, url_prefix="/api")


def _payload() -> dict:
    if request.is_json:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            raise ServiceError("JSON body 必须是对象")
        return data
    return {k: v for k, v in request.form.items() if v != ""}


def _want_json() -> bool:
    return request.is_json or request.path.startswith("/api/")


def _handle(callable_, *args):
    """统一执行服务调用，HTML 出错回页面、JSON 出错回错误体。"""
    try:
        with write_tx() as conn:
            result = callable_(conn, *args)
    except ServiceError as exc:
        if _want_json():
            return jsonify({"error": exc.message}), exc.code
        flash(f"操作被拒：{exc.message}", "error")
        return redirect(request.referrer or url_for("page_dashboard"))
    if _want_json():
        return jsonify({"ok": True, "data": result})
    flash(f"操作成功：{result}", "ok")
    return redirect(request.referrer or url_for("page_dashboard"))


# ---------------- JSON API ----------------

@api.post("/accounts")
def api_create_account():
    return _handle(services.create_account, _payload().get("account_id"))


@api.post("/lock")
def api_lock():
    p = _payload()
    return _handle(services.lock_coins, p.get("account_id"), p.get("amount"))


@api.post("/orders")
def api_place_order():
    p = _payload()
    return _handle(services.place_sell_order,
                   p.get("seller_id"), p.get("side"), p.get("qty"))


@api.post("/orders/<int:order_id>/cancel")
def api_cancel_order(order_id):
    return _handle(services.cancel_sell_order, order_id)


@api.post("/trades")
def api_report_trade():
    p = _payload()
    return _handle(services.report_trade,
                   p.get("order_id"), p.get("buyer_id"), p.get("qty"))


@api.post("/resolve")
def api_resolve():
    return _handle(services.resolve_market, _payload().get("winning_side"))


@api.post("/redeem")
def api_redeem():
    p = _payload()
    return _handle(services.redeem, p.get("account_id"),
                   p.get("request_no"), p.get("side"), p.get("qty"))


@api.post("/merge-offers")
def api_create_merge_offer():
    p = _payload()
    return _handle(services.create_merge_offer,
                   p.get("offerer_id"), p.get("invitee_id"),
                   p.get("offerer_side"), p.get("pair_count"),
                   p.get("offerer_coins"))


@api.post("/merge-offers/<int:offer_id>/cancel")
def api_cancel_merge_offer(offer_id):
    p = _payload()
    return _handle(services.cancel_merge_offer, offer_id,
                   p.get("requester_id"))


@api.post("/merge-offers/<int:offer_id>/accept")
def api_accept_merge_offer(offer_id):
    p = _payload()
    return _handle(services.accept_merge_offer, offer_id,
                   p.get("invitee_id"))


@api.get("/accounts/<account_id>")
def api_account(account_id):
    data = queries.get_account(account_id)
    if data is None:
        return jsonify({"error": "账户不存在"}), 404
    return jsonify({"ok": True, "data": data})


@api.get("/orders")
def api_orders():
    return jsonify({"ok": True, "data": queries.list_orders(
        status=request.args.get("status") or None,
        page=request.args.get("page", 1),
        page_size=request.args.get("page_size", 50),
    )})


@api.get("/orders/<int:order_id>")
def api_order(order_id):
    data = queries.get_order(order_id)
    if data is None:
        return jsonify({"error": "挂单不存在"}), 404
    return jsonify({"ok": True, "data": data})


@api.get("/merge-offers")
def api_merge_offers():
    return jsonify({"ok": True, "data": queries.list_merge_offers(
        status=request.args.get("status") or None,
        page=request.args.get("page", 1),
        page_size=request.args.get("page_size", 50),
    )})


@api.get("/merge-offers/<int:offer_id>")
def api_merge_offer(offer_id):
    data = queries.get_merge_offer(offer_id)
    if data is None:
        return jsonify({"error": "邀约不存在"}), 404
    return jsonify({"ok": True, "data": data})


@api.get("/merge-receipts")
def api_merge_receipts():
    return jsonify({"ok": True, "data": queries.list_merge_receipts(
        page=request.args.get("page", 1),
        page_size=request.args.get("page_size", 50),
    )})

@api.get("/health")
def api_health():
    return jsonify({"ok": True, "data": queries.verify_invariants()})


# ---------------- 网页 ----------------

def page_dashboard():
    return render_template(
        "dashboard.html",
        market=queries.get_market(),
        accounts=queries.list_accounts()[:20],
        invariants=queries.verify_invariants(),
    )


def page_accounts():
    return render_template("accounts.html",
                           accounts=queries.list_accounts(),
                           market=queries.get_market())


def page_account_detail(account_id):
    data = queries.get_account(account_id)
    if data is None:
        abort(404)
    return render_template("account_detail.html", a=data)


def page_orders():
    status = request.args.get("status") or None
    page = request.args.get("page", 1)
    data = queries.list_orders(status=status, page=page)
    return render_template("orders.html", data=data, status=status or "")


def page_order_detail(order_id):
    data = queries.get_order(order_id)
    if data is None:
        abort(404)
    return render_template("order_detail.html", o=data)


def page_trades():
    data = queries.list_trades(page=request.args.get("page", 1))
    return render_template("trades.html", data=data)


def page_events():
    data = queries.list_events(page=request.args.get("page", 1))
    return render_template("events.html", data=data)


def page_merge_offers():
    status = request.args.get("status") or None
    page = request.args.get("page", 1)
    data = queries.list_merge_offers(status=status, page=page)
    receipts = queries.list_merge_receipts(page=1, page_size=20)
    return render_template("merge_offers.html", data=data,
                           receipts=receipts, status=status or "")


def page_merge_offer_detail(offer_id):
    data = queries.get_merge_offer(offer_id)
    if data is None:
        abort(404)
    return render_template("merge_offer_detail.html", o=data)


def create_app() -> Flask:
    app = Flask(__name__)
    app.secret_key = "offline-prediction-market-drill"
    app.register_blueprint(api)

    app.add_url_rule("/", view_func=page_dashboard)
    app.add_url_rule("/accounts", view_func=page_accounts)
    app.add_url_rule("/accounts/<account_id>", view_func=page_account_detail)
    app.add_url_rule("/orders", view_func=page_orders)
    app.add_url_rule("/orders/<int:order_id>", view_func=page_order_detail)
    app.add_url_rule("/trades", view_func=page_trades)
    app.add_url_rule("/events", view_func=page_events)
    app.add_url_rule("/merge-offers", view_func=page_merge_offers)
    app.add_url_rule("/merge-offers/<int:offer_id>",
                     view_func=page_merge_offer_detail)

    # 表单 POST（逻辑与 API 共用同一服务层）
    app.add_url_rule("/web/accounts", view_func=api_create_account,
                     methods=["POST"])
    app.add_url_rule("/web/lock", view_func=api_lock, methods=["POST"])
    app.add_url_rule("/web/orders", view_func=api_place_order, methods=["POST"])
    app.add_url_rule("/web/orders/<int:order_id>/cancel",
                     view_func=api_cancel_order, methods=["POST"])
    app.add_url_rule("/web/trades", view_func=api_report_trade, methods=["POST"])
    app.add_url_rule("/web/resolve", view_func=api_resolve, methods=["POST"])
    app.add_url_rule("/web/redeem", view_func=api_redeem, methods=["POST"])
    app.add_url_rule("/web/merge-offers", view_func=api_create_merge_offer,
                     methods=["POST"])
    app.add_url_rule("/web/merge-offers/<int:offer_id>/cancel",
                     view_func=api_cancel_merge_offer, methods=["POST"])
    app.add_url_rule("/web/merge-offers/<int:offer_id>/accept",
                     view_func=api_accept_merge_offer, methods=["POST"])

    @app.errorhandler(ServiceError)
    def handle_service_error(exc):
        return jsonify({"error": exc.message}), exc.code

    @app.template_filter("yesno_zh")
    def yesno_zh(value):
        return {"yes": "是票", "no": "否票", "open": "未结",
                "cancelled": "已撤", "filled": "全成",
                "invalidated": "已失效"}.get(value, value)

    @app.template_filter("offer_status_zh")
    def offer_status_zh(value):
        return {"open": "待接", "withdrawn": "已撤回",
                "filled": "已成交", "void": "定局作废"}.get(value, value)

    init_db()
    return app


app = create_app()
