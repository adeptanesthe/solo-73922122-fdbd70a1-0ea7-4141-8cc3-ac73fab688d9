"""预测市场核心业务规则（所有写操作都在 write_tx 内串行入账）。

入账顺序由 events.seq（SQLite 自增）记录，确认结果与报成交严格按
拿到写锁的先后生效。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from uuid import uuid4

from .errors import ServiceError

SIDES = ("yes", "no")


def _opposite(side: str) -> str:
    return "no" if side == "yes" else "yes"


# ---------- 内部工具 ----------

def _log_event(conn: sqlite3.Connection, kind: str, payload: dict) -> int:
    cur = conn.execute(
        "INSERT INTO events(kind, payload_json) VALUES (?, ?)",
        (kind, json.dumps(payload, ensure_ascii=False, sort_keys=True)),
    )
    return int(cur.lastrowid)


def _ensure_account(conn: sqlite3.Connection, account_id: str) -> None:
    row = conn.execute(
        "SELECT 1 FROM accounts WHERE account_id = ?", (account_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(f"账户不存在: {account_id}", 404)


def _market_row(conn: sqlite3.Connection) -> sqlite3.Row:
    return conn.execute("SELECT * FROM market WHERE id = 1").fetchone()


def _assert_market_open(conn: sqlite3.Connection) -> None:
    if _market_row(conn)["winning_side"] is not None:
        raise ServiceError("市场结果已确认，挂单与报成交均已停止", 409)


def _adjust_ticket(
    conn: sqlite3.Connection,
    account_id: str,
    side: str,
    free_delta: int = 0,
    locked_delta: int = 0,
) -> None:
    cur = conn.execute(
        """
        UPDATE tickets
           SET free_qty = free_qty + ?, locked_qty = locked_qty + ?
         WHERE account_id = ? AND side = ?
        """,
        (free_delta, locked_delta, account_id, side),
    )
    if cur.rowcount == 0:
        if free_delta < 0 or locked_delta < 0:
            raise ServiceError("票份不足，操作被拒收", 400)
        conn.execute(
            "INSERT INTO tickets(account_id, side, free_qty, locked_qty)"
            " VALUES (?, ?, ?, ?)",
            (account_id, side, free_delta, locked_delta),
        )


def _parse_int(value, name: str, minimum: int | None = None) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise ServiceError(f"{name} 必须是整数")
    if minimum is not None and result < minimum:
        raise ServiceError(f"{name} 必须 >= {minimum}")
    return result


def _canonical_hash(content: dict) -> str:
    raw = json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------- 账户与锁入 ----------

def create_account(conn: sqlite3.Connection, account_id: str | None = None) -> dict:
    if account_id is None or str(account_id).strip() == "":
        account_id = f"acct_{uuid4().hex[:12]}"
    account_id = str(account_id).strip()
    exists = conn.execute(
        "SELECT 1 FROM accounts WHERE account_id = ?", (account_id,)
    ).fetchone()
    if exists:
        raise ServiceError(f"账户已存在: {account_id}", 409)
    conn.execute("INSERT INTO accounts(account_id) VALUES (?)", (account_id,))
    conn.execute("INSERT INTO balances(account_id) VALUES (?)", (account_id,))
    seq = _log_event(conn, "account_created", {"account_id": account_id})
    return {"account_id": account_id, "event_seq": seq}


def lock_coins(conn: sqlite3.Connection, account_id: str, amount: int) -> dict:
    """锁入 N 枚抵押币：铸造 N 份是票 + N 份否票。"""
    amount = _parse_int(amount, "锁入数量", minimum=1)
    _ensure_account(conn, account_id)
    for side in SIDES:
        _adjust_ticket(conn, account_id, side, free_delta=amount)
    seq = _log_event(
        conn,
        "coins_locked",
        {"account_id": account_id, "amount": amount,
         "minted": {"yes": amount, "no": amount}},
    )
    return {"account_id": account_id, "locked_coins": amount,
            "yes_shares": amount, "no_shares": amount, "event_seq": seq}


# ---------- 挂单 / 撤单 / 报成交 ----------

def place_sell_order(
    conn: sqlite3.Connection, seller_id: str, side: str, qty: int
) -> dict:
    if side not in SIDES:
        raise ServiceError("side 只能是 yes 或 no")
    qty = _parse_int(qty, "挂单份数", minimum=1)
    _ensure_account(conn, seller_id)
    _assert_market_open(conn)

    cur = conn.execute(
        """
        UPDATE tickets
           SET free_qty = free_qty - ?, locked_qty = locked_qty + ?
         WHERE account_id = ? AND side = ? AND free_qty >= ?
        """,
        (qty, qty, seller_id, side, qty),
    )
    if cur.rowcount == 0:
        raise ServiceError("可挂卖的空余票份不足，挂单被拒收")

    cur = conn.execute(
        "INSERT INTO sell_orders(seller_id, side, qty_total) VALUES (?, ?, ?)",
        (seller_id, side, qty),
    )
    order_id = int(cur.lastrowid)
    seq = _log_event(
        conn, "order_placed",
        {"order_id": order_id, "seller_id": seller_id, "side": side, "qty": qty},
    )
    return {"order_id": order_id, "seller_id": seller_id, "side": side,
            "qty_total": qty, "status": "open", "event_seq": seq}


def cancel_sell_order(conn: sqlite3.Connection, order_id: int) -> dict:
    """撤销余单：把未成交的锁定份数解锁回卖家。"""
    order_id = _parse_int(order_id, "单号")
    order = conn.execute(
        "SELECT * FROM sell_orders WHERE order_id = ?", (order_id,)
    ).fetchone()
    if order is None:
        raise ServiceError(f"挂单不存在: {order_id}", 404)
    if order["status"] != "open":
        raise ServiceError("仅未结挂单可以撤销余单", 409)

    remaining = order["qty_total"] - order["qty_filled"] - order["qty_cancelled"]
    if remaining <= 0:
        raise ServiceError("该单没有可撤销的余单")
    conn.execute(
        "UPDATE sell_orders SET qty_cancelled = ?, status = 'cancelled'"
        " WHERE order_id = ?",
        (order["qty_cancelled"] + remaining, order_id),
    )
    _adjust_ticket(conn, order["seller_id"], order["side"],
                   free_delta=remaining, locked_delta=-remaining)
    seq = _log_event(
        conn, "order_cancelled",
        {"order_id": order_id, "seller_id": order["seller_id"],
         "side": order["side"], "unlocked_qty": remaining,
         "filled_qty": order["qty_filled"]},
    )
    return {"order_id": order_id, "unlocked_qty": remaining,
            "filled_qty": order["qty_filled"], "status": "cancelled",
            "event_seq": seq}


def report_trade(
    conn: sqlite3.Connection, order_id: int, buyer_id: str, qty: int
) -> dict:
    """按单号报成交：允许部分成交，锁定票转给买家。"""
    order_id = _parse_int(order_id, "单号")
    qty = _parse_int(qty, "成交份数", minimum=1)
    _ensure_account(conn, buyer_id)
    order = conn.execute(
        "SELECT * FROM sell_orders WHERE order_id = ?", (order_id,)
    ).fetchone()
    if order is None:
        raise ServiceError(f"挂单不存在: {order_id}", 404)
    if order["status"] != "open":
        raise ServiceError("该单据已非未结状态，报成交被拒收", 409)
    _assert_market_open(conn)
    if buyer_id == order["seller_id"]:
        raise ServiceError("买家不能与卖家为同一账户")

    remaining = order["qty_total"] - order["qty_filled"] - order["qty_cancelled"]
    if qty > remaining:
        raise ServiceError(f"成交份数 {qty} 超过余单份数 {remaining}，拒收")

    new_filled = order["qty_filled"] + qty
    new_status = "filled" if new_filled >= order["qty_total"] else "open"
    conn.execute(
        "UPDATE sell_orders SET qty_filled = ?, status = ? WHERE order_id = ?",
        (new_filled, new_status, order_id),
    )
    # 卖家锁定的票直接付出（不回空余），买家得到自由持有票。
    _adjust_ticket(conn, order["seller_id"], order["side"], locked_delta=-qty)
    _adjust_ticket(conn, buyer_id, order["side"], free_delta=qty)

    cur = conn.execute(
        "INSERT INTO trades(order_id, seller_id, buyer_id, side, qty)"
        " VALUES (?, ?, ?, ?, ?)",
        (order_id, order["seller_id"], buyer_id, order["side"], qty),
    )
    trade_id = int(cur.lastrowid)
    seq = _log_event(
        conn, "trade_reported",
        {"trade_id": trade_id, "order_id": order_id,
         "seller_id": order["seller_id"], "buyer_id": buyer_id,
         "side": order["side"], "qty": qty,
         "remaining_qty": remaining - qty},
    )
    return {"trade_id": trade_id, "order_id": order_id,
            "seller_id": order["seller_id"], "buyer_id": buyer_id,
            "side": order["side"], "qty": qty,
            "remaining_qty": remaining - qty, "order_status": new_status,
            "event_seq": seq}


# ---------- 确认结果 ----------

def resolve_market(conn: sqlite3.Connection, winning_side: str) -> dict:
    if winning_side not in SIDES:
        raise ServiceError("winning_side 只能是 yes 或 no")
    market = _market_row(conn)
    if market["winning_side"] is not None:
        raise ServiceError(
            f"市场结果已确认为 {market['winning_side']}，结果只能定一次", 409
        )

    invalidated = conn.execute(
        "SELECT COUNT(*) AS c FROM sell_orders WHERE status = 'open'"
    ).fetchone()["c"]

    # 合并退币邀约的锁票一并归还（一条集合式 UPDATE，不逐张读取或改写邀约：
    # 即使有一万张待接邀约，定局也与邀约数量无关）。邀约行保持 open，
    # 由市场状态惰性判废，接单入口会拒收，胜票回到自由仓立即可兑。
    conn.execute(
        """
        UPDATE tickets
           SET offer_locked_qty = 0,
               free_qty = free_qty + offer_locked_qty
         WHERE offer_locked_qty > 0
        """
    )

    # 余单失效：锁定票全部解锁回原卖家（胜票之后可兑付，败票归零）。
    conn.execute(
        """
        UPDATE tickets
           SET locked_qty = locked_qty - s.rem,
               free_qty   = free_qty + s.rem
          FROM (
                SELECT seller_id, side,
                       SUM(qty_total - qty_filled - qty_cancelled) AS rem
                  FROM sell_orders
                 WHERE status = 'open'
                 GROUP BY seller_id, side
               ) AS s
         WHERE tickets.account_id = s.seller_id
           AND tickets.side = s.side
           AND s.rem > 0
        """
    )
    conn.execute(
        """
        UPDATE sell_orders
           SET qty_cancelled = qty_cancelled
                 + (qty_total - qty_filled - qty_cancelled),
               status = 'invalidated'
         WHERE status = 'open'
        """
    )
    seq = _log_event(
        conn, "market_resolved",
        {"winning_side": winning_side, "invalidated_orders": invalidated},
    )
    conn.execute(
        "UPDATE market SET winning_side = ?, resolved_seq = ?,"
        " resolved_at = datetime('now') WHERE id = 1",
        (winning_side, seq),
    )
    return {"winning_side": winning_side,
            "invalidated_orders": invalidated, "event_seq": seq}


# ---------- 合并退币邀约 ----------

def create_merge_offer(
    conn: sqlite3.Connection, offerer_id: str, invitee_id: str,
    offerer_side: str, pair_count: int, offerer_coins: int,
) -> dict:
    """发邀约：锁住本方 pair_count 份自由票；退币分配需两户合计 = 对数。"""
    if offerer_side not in SIDES:
        raise ServiceError("票种只能是 yes 或 no")
    pair_count = _parse_int(pair_count, "对数", minimum=1)
    offerer_coins = _parse_int(offerer_coins, "本方分币数", minimum=0)
    invitee_coins = pair_count - offerer_coins
    if invitee_coins < 0:
        raise ServiceError("两户分币数均为非负整数，且合计必须等于对数")
    _ensure_account(conn, offerer_id)
    _ensure_account(conn, invitee_id)
    if offerer_id == invitee_id:
        raise ServiceError("受邀户不能与发单人为同一账户")
    _assert_market_open(conn)

    # 只锁自由票：挂卖单锁住的票不能进邀约；锁后这些票也不能再挂卖单。
    cur = conn.execute(
        """
        UPDATE tickets
           SET free_qty = free_qty - ?, offer_locked_qty = offer_locked_qty + ?
         WHERE account_id = ? AND side = ? AND free_qty >= ?
        """,
        (pair_count, pair_count, offerer_id, offerer_side, pair_count),
    )
    if cur.rowcount == 0:
        raise ServiceError("可邀约的自由票份不足，邀约被拒收")

    cur = conn.execute(
        """
        INSERT INTO merge_offers
            (offerer_id, invitee_id, offerer_side, pair_count,
             offerer_coins, invitee_coins)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (offerer_id, invitee_id, offerer_side, pair_count,
         offerer_coins, invitee_coins),
    )
    offer_id = int(cur.lastrowid)
    seq = _log_event(
        conn, "merge_offer_created",
        {"offer_id": offer_id, "offerer_id": offerer_id,
         "invitee_id": invitee_id, "offerer_side": offerer_side,
         "pair_count": pair_count, "offerer_coins": offerer_coins,
         "invitee_coins": invitee_coins},
    )
    return {"offer_id": offer_id, "offerer_id": offerer_id,
            "invitee_id": invitee_id, "offerer_side": offerer_side,
            "pair_count": pair_count, "offerer_coins": offerer_coins,
            "invitee_coins": invitee_coins, "status": "open",
            "event_seq": seq}


def cancel_merge_offer(conn: sqlite3.Connection, offer_id: int,
                       requester_id: str) -> dict:
    """发单人撤回邀约并解锁。定局后撤回只置作废，不再有锁票可解。"""
    offer_id = _parse_int(offer_id, "邀约号")
    offer = conn.execute(
        "SELECT * FROM merge_offers WHERE offer_id = ?", (offer_id,)
    ).fetchone()
    if offer is None:
        raise ServiceError(f"邀约不存在: {offer_id}", 404)
    if offer["offerer_id"] != requester_id:
        raise ServiceError("只有发单人可以撤回自己的邀约", 403)
    if offer["status"] != "open":
        raise ServiceError("仅待接邀约可以撤回", 409)

    market = _market_row(conn)
    if market["winning_side"] is not None:
        # 定局先入账：邀约当即作废；锁票已在定局事务里批量归还，此处只置状态。
        conn.execute(
            "UPDATE merge_offers SET status = 'withdrawn' WHERE offer_id = ?",
            (offer_id,),
        )
        seq = _log_event(
            conn, "merge_offer_voided",
            {"offer_id": offer_id, "reason": "market_resolved",
             "unlocked_qty": 0},
        )
        return {"offer_id": offer_id, "status": "withdrawn",
                "unlocked_qty": 0, "event_seq": seq}

    # 邀约锁票归还到自由仓（条件 UPDATE 保证不会出现负锁仓）。
    cur = conn.execute(
        """
        UPDATE tickets
           SET free_qty = free_qty + ?,
               offer_locked_qty = offer_locked_qty - ?
         WHERE account_id = ? AND side = ? AND offer_locked_qty >= ?
        """,
        (offer["pair_count"], offer["pair_count"], offer["offerer_id"],
         offer["offerer_side"], offer["pair_count"]),
    )
    if cur.rowcount == 0:
        raise ServiceError("邀约锁票账实不符，撤回整体回滚")
    conn.execute(
        "UPDATE merge_offers SET status = 'withdrawn' WHERE offer_id = ?",
        (offer_id,),
    )
    seq = _log_event(
        conn, "merge_offer_cancelled",
        {"offer_id": offer_id, "offerer_id": offer["offerer_id"],
         "side": offer["offerer_side"], "unlocked_qty": offer["pair_count"]},
    )
    return {"offer_id": offer_id, "status": "withdrawn",
            "unlocked_qty": offer["pair_count"], "event_seq": seq}


def accept_merge_offer(conn: sqlite3.Connection, offer_id: int,
                       invitee_id: str) -> dict:
    """受邀户接单：交齐等量自由反向票，双方票销毁，托管币按约转入两户余额。"""
    offer_id = _parse_int(offer_id, "邀约号")
    _ensure_account(conn, invitee_id)

    offer = conn.execute(
        "SELECT * FROM merge_offers WHERE offer_id = ?", (offer_id,)
    ).fetchone()
    if offer is None:
        raise ServiceError(f"邀约不存在: {offer_id}", 404)
    if offer["status"] != "open":
        raise ServiceError("该邀约已不是待接状态，接单被拒收", 409)
    if offer["invitee_id"] != invitee_id:
        raise ServiceError("只有受邀户可以接此邀约", 403)
    # 定局先入账：待接邀约当即作废，接单一律拒收（邀约行惰性判废）。
    _assert_market_open(conn)

    pair_count = offer["pair_count"]
    offerer_side = offer["offerer_side"]
    invitee_side = _opposite(offerer_side)

    # 受邀户交齐等量的自由反向票（自由票才有效；挂单/邀约锁定的票不能交）。
    cur = conn.execute(
        """
        UPDATE tickets
           SET free_qty = free_qty - ?
         WHERE account_id = ? AND side = ? AND free_qty >= ?
        """,
        (pair_count, invitee_id, invitee_side, pair_count),
    )
    if cur.rowcount == 0:
        # 票不够：邀约仍待接，账面照旧（不写任何流水、不改任何余额）。
        raise ServiceError("受邀户自由反向票不足，接单被拒收；邀约仍待接")

    # 发单人的票从邀约锁定仓直接销毁（条件不命中说明账实不符，整体回滚）。
    cur = conn.execute(
        """
        UPDATE tickets
           SET offer_locked_qty = offer_locked_qty - ?
         WHERE account_id = ? AND side = ? AND offer_locked_qty >= ?
        """,
        (pair_count, offer["offerer_id"], offerer_side, pair_count),
    )
    if cur.rowcount == 0:
        raise ServiceError("发单人邀约锁票账实不符，接单整体回滚")

    # 托管币按约定转入两户自由余额（合计恰为对数 = 释放的托管币数）。
    if offer["offerer_coins"] > 0:
        conn.execute(
            "UPDATE balances SET free_coins = free_coins + ?"
            " WHERE account_id = ?",
            (offer["offerer_coins"], offer["offerer_id"]),
        )
    if offer["invitee_coins"] > 0:
        conn.execute(
            "UPDATE balances SET free_coins = free_coins + ?"
            " WHERE account_id = ?",
            (offer["invitee_coins"], invitee_id),
        )

    conn.execute(
        "UPDATE merge_offers SET status = 'filled', filled_at = datetime('now')"
        " WHERE offer_id = ?",
        (offer_id,),
    )
    seq = _log_event(
        conn, "merge_offer_filled",
        {"offer_id": offer_id, "offerer_id": offer["offerer_id"],
         "invitee_id": invitee_id, "offerer_side": offerer_side,
         "pair_count": pair_count,
         "offerer_coins": offer["offerer_coins"],
         "invitee_coins": offer["invitee_coins"]},
    )
    cur = conn.execute(
        """
        INSERT INTO merge_receipts
            (offer_id, offerer_id, invitee_id, offerer_side, pair_count,
             offerer_coins, invitee_coins, event_seq)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (offer_id, offer["offerer_id"], invitee_id, offerer_side,
         pair_count, offer["offerer_coins"], offer["invitee_coins"], seq),
    )
    receipt_id = int(cur.lastrowid)
    return {"receipt_id": receipt_id, "offer_id": offer_id,
            "offerer_id": offer["offerer_id"], "invitee_id": invitee_id,
            "offerer_side": offerer_side, "pair_count": pair_count,
            "offerer_coins": offer["offerer_coins"],
            "invitee_coins": offer["invitee_coins"],
            "event_seq": seq, "status": "filled"}


# ---------- 兑付（幂等） ----------

def redeem(
    conn: sqlite3.Connection, account_id: str, request_no: str,
    side: str, qty: int,
) -> dict:
    request_no = str(request_no or "").strip()
    if not request_no:
        raise ServiceError("兑付请求号不能为空")
    if side not in SIDES:
        raise ServiceError("side 只能是 yes 或 no")
    qty = _parse_int(qty, "兑付份数", minimum=1)
    _ensure_account(conn, account_id)

    content = {"account_id": account_id, "request_no": request_no,
               "side": side, "qty": qty}
    content_hash = _canonical_hash(content)

    existing = conn.execute(
        "SELECT * FROM redemptions WHERE account_id = ? AND request_no = ?",
        (account_id, request_no),
    ).fetchone()
    if existing is not None:
        if existing["content_hash"] != content_hash:
            raise ServiceError(
                "同号兑付请求内容与原请求不一致，已拒收（原回执不被覆盖）", 409
            )
        return {"redemption_id": existing["redemption_id"],
                "request_no": request_no, "account_id": account_id,
                "side": existing["winning_side"], "qty": existing["qty"],
                "coins_paid": existing["coins_paid"],
                "event_seq": existing["event_seq"], "idempotent": True}

    market = _market_row(conn)
    if market["winning_side"] is None:
        raise ServiceError("市场尚未确认结果，不能兑付", 409)
    if side != market["winning_side"]:
        raise ServiceError("败票兑零：该方向票份无价值，兑付被拒收且不改账")

    cur = conn.execute(
        """
        UPDATE tickets
           SET free_qty = free_qty - ?
         WHERE account_id = ? AND side = ? AND free_qty >= ?
        """,
        (qty, account_id, side, qty),
    )
    if cur.rowcount == 0:
        raise ServiceError("胜票份数不足，超额兑付被拒收且不改账")

    conn.execute(
        "UPDATE balances SET free_coins = free_coins + ? WHERE account_id = ?",
        (qty, account_id),
    )
    seq = _log_event(conn, "redeemed",
                     {"account_id": account_id, "request_no": request_no,
                      "side": side, "qty": qty, "coins_paid": qty})
    cur = conn.execute(
        """
        INSERT INTO redemptions
            (request_no, account_id, winning_side, qty, content_hash,
             coins_paid, event_seq)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (request_no, account_id, side, qty, content_hash, qty, seq),
    )
    return {"redemption_id": int(cur.lastrowid), "request_no": request_no,
            "account_id": account_id, "side": side, "qty": qty,
            "coins_paid": qty, "event_seq": seq, "idempotent": False}
