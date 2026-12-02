"""只读查询：按户核对锁定、持有、可兑份数等。"""
from __future__ import annotations

import json
import sqlite3

from .db import read_tx

PAGE_SIZE = 50
MAX_PAGE_SIZE = 200


def _page_args(page: int, page_size: int) -> tuple[int, int]:
    page = max(1, int(page or 1))
    page_size = min(MAX_PAGE_SIZE, max(1, int(page_size or PAGE_SIZE)))
    return page, (page - 1) * page_size


def get_market() -> dict:
    with read_tx() as conn:
        row = conn.execute("SELECT * FROM market WHERE id = 1").fetchone()
        open_orders = conn.execute(
            "SELECT COUNT(*) AS c FROM sell_orders WHERE status = 'open'"
        ).fetchone()["c"]
        totals = conn.execute(
            "SELECT COALESCE(SUM(free_coins),0) AS free_coins,"
            " (SELECT COALESCE(SUM(free_qty + locked_qty),0) FROM tickets WHERE side='yes')"
            " AS yes_qty,"
            " (SELECT COALESCE(SUM(free_qty + locked_qty),0) FROM tickets WHERE side='no')"
            " AS no_qty"
            " FROM balances"
        ).fetchone()
        # 托管币 = 累计锁入 − 已兑付兑回（兑付销毁胜票后票÷2 不再准确）。
        locked_total = 0
        for r in conn.execute(
            "SELECT payload_json FROM events WHERE kind = 'coins_locked'"
        ).fetchall():
            locked_total += json.loads(r["payload_json"]).get("amount", 0)
        redeemed_total = conn.execute(
            "SELECT COALESCE(SUM(coins_paid),0) AS c FROM redemptions"
        ).fetchone()["c"]
        return {
            "winning_side": row["winning_side"],
            "resolved_at": row["resolved_at"],
            "resolved_seq": row["resolved_seq"],
            "open_orders": open_orders,
            "total_free_coins": totals["free_coins"],
            "total_yes": totals["yes_qty"],
            "total_no": totals["no_qty"],
            "escrow_coins": locked_total - redeemed_total,
        }


def list_accounts() -> list[dict]:
    with read_tx() as conn:
        rows = conn.execute(
            """
            SELECT a.account_id,
                   b.free_coins,
                   COALESCE((SELECT free_qty FROM tickets t
                              WHERE t.account_id = a.account_id AND t.side = 'yes'),0)
                       AS yes_free,
                   COALESCE((SELECT locked_qty FROM tickets t
                              WHERE t.account_id = a.account_id AND t.side = 'yes'),0)
                       AS yes_locked,
                   COALESCE((SELECT free_qty FROM tickets t
                              WHERE t.account_id = a.account_id AND t.side = 'no'),0)
                       AS no_free,
                   COALESCE((SELECT locked_qty FROM tickets t
                              WHERE t.account_id = a.account_id AND t.side = 'no'),0)
                       AS no_locked
              FROM accounts a JOIN balances b ON b.account_id = a.account_id
             ORDER BY a.account_id
            """
        ).fetchall()
        market = conn.execute(
            "SELECT winning_side FROM market WHERE id = 1"
        ).fetchone()
        winning = market["winning_side"]
        locked_map = {
            r["account_id"]: r["amount"]
            for r in conn.execute(
                "SELECT json_extract(payload_json, '$.account_id') AS account_id,"
                " SUM(json_extract(payload_json, '$.amount')) AS amount"
                " FROM events WHERE kind = 'coins_locked' GROUP BY account_id"
            ).fetchall()
        }
        redeemed_map = {
            r["account_id"]: r["coins"]
            for r in conn.execute(
                "SELECT account_id, SUM(coins_paid) AS coins"
                " FROM redemptions GROUP BY account_id"
            ).fetchall()
        }
        result = []
        for r in rows:
            locked_coins = (locked_map.get(r["account_id"], 0)
                            - redeemed_map.get(r["account_id"], 0))
            if winning == "yes":
                redeemable = r["yes_free"]
            elif winning == "no":
                redeemable = r["no_free"]
            else:
                redeemable = 0
            result.append({
                "account_id": r["account_id"],
                "free_coins": r["free_coins"],
                "locked_coins": locked_coins,
                "yes_free": r["yes_free"], "yes_locked": r["yes_locked"],
                "no_free": r["no_free"], "no_locked": r["no_locked"],
                "redeemable_qty": redeemable,
            })
        return result


def get_account(account_id: str) -> dict:
    with read_tx() as conn:
        acct = conn.execute(
            "SELECT * FROM accounts WHERE account_id = ?", (account_id,)
        ).fetchone()
        if acct is None:
            return None
        bal = conn.execute(
            "SELECT * FROM balances WHERE account_id = ?", (account_id,)
        ).fetchone()
        tickets = {r["side"]: dict(r) for r in conn.execute(
            "SELECT * FROM tickets WHERE account_id = ?", (account_id,)
        ).fetchall()}
        market = conn.execute(
            "SELECT * FROM market WHERE id = 1"
        ).fetchone()
        winning = market["winning_side"]

        def q(side: str, col: str) -> int:
            return tickets.get(side, {}).get(col, 0)

        held = sum(q(s, "free_qty") + q(s, "locked_qty") for s in ("yes", "no"))
        locked_total = conn.execute(
            "SELECT COALESCE(SUM(json_extract(payload_json, '$.amount')),0) AS a"
            " FROM events WHERE kind = 'coins_locked'"
            " AND json_extract(payload_json, '$.account_id') = ?",
            (account_id,),
        ).fetchone()["a"]
        redeemed_total = conn.execute(
            "SELECT COALESCE(SUM(coins_paid),0) AS c FROM redemptions"
            " WHERE account_id = ?",
            (account_id,),
        ).fetchone()["c"]
        if winning == "yes":
            redeemable = q("yes", "free_qty")
        elif winning == "no":
            redeemable = q("no", "free_qty")
        else:
            redeemable = 0
        redemptions = conn.execute(
            "SELECT * FROM redemptions WHERE account_id = ?"
            " ORDER BY redemption_id",
            (account_id,),
        ).fetchall()
        return {
            "account_id": account_id,
            "created_at": acct["created_at"],
            "free_coins": bal["free_coins"],
            "tickets": {s: {"free": q(s, "free_qty"),
                            "locked": q(s, "locked_qty"),
                            "total": q(s, "free_qty") + q(s, "locked_qty")}
                        for s in ("yes", "no")},
            "held_tickets": held,
            "locked_coins": locked_total - redeemed_total,
            "redeemable_qty": redeemable,
            "winning_side": winning,
            "redemptions": [dict(r) for r in redemptions],
        }


def list_orders(status: str | None = None, page: int = 1,
                page_size: int = PAGE_SIZE) -> dict:
    page, offset = _page_args(page, page_size)
    page_size = min(MAX_PAGE_SIZE, max(1, int(page_size or PAGE_SIZE)))
    with read_tx() as conn:
        where = ""
        params: list = []
        if status:
            where = "WHERE status = ?"
            params.append(status)
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM sell_orders {where}", params
        ).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM sell_orders {where}"
            " ORDER BY order_id LIMIT ? OFFSET ?",
            params + [page_size, offset],
        ).fetchall()
        return {"rows": [dict(r) for r in rows], "total": total,
                "page": page, "page_size": page_size,
                "pages": max(1, (total + page_size - 1) // page_size)}


def list_trades(page: int = 1, page_size: int = PAGE_SIZE) -> dict:
    page, offset = _page_args(page, page_size)
    page_size = min(MAX_PAGE_SIZE, max(1, int(page_size or PAGE_SIZE)))
    with read_tx() as conn:
        total = conn.execute("SELECT COUNT(*) AS c FROM trades").fetchone()["c"]
        rows = conn.execute(
            "SELECT * FROM trades ORDER BY trade_id DESC LIMIT ? OFFSET ?",
            (page_size, offset),
        ).fetchall()
        return {"rows": [dict(r) for r in rows], "total": total,
                "page": page, "page_size": page_size,
                "pages": max(1, (total + page_size - 1) // page_size)}


def list_events(page: int = 1, page_size: int = PAGE_SIZE) -> dict:
    page, offset = _page_args(page, page_size)
    page_size = min(MAX_PAGE_SIZE, max(1, int(page_size or PAGE_SIZE)))
    with read_tx() as conn:
        total = conn.execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"]
        rows = conn.execute(
            "SELECT * FROM events ORDER BY seq DESC LIMIT ? OFFSET ?",
            (page_size, offset),
        ).fetchall()
        return {"rows": [dict(r) for r in rows], "total": total,
                "page": page, "page_size": page_size,
                "pages": max(1, (total + page_size - 1) // page_size)}


def get_order(order_id: int) -> dict | None:
    with read_tx() as conn:
        row = conn.execute(
            "SELECT * FROM sell_orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        if row is None:
            return None
        trades = conn.execute(
            "SELECT * FROM trades WHERE order_id = ? ORDER BY trade_id",
            (order_id,),
        ).fetchall()
        data = dict(row)
        if row["status"] == "open":
            data["remaining"] = (row["qty_total"]
                                 - row["qty_filled"] - row["qty_cancelled"])
        else:
            data["remaining"] = 0
        data["trades"] = [dict(t) for t in trades]
        return data


def get_redemption(account_id: str, request_no: str) -> dict | None:
    with read_tx() as conn:
        row = conn.execute(
            "SELECT * FROM redemptions WHERE account_id = ? AND request_no = ?",
            (account_id, request_no),
        ).fetchone()
        return dict(row) if row else None


def verify_invariants() -> dict:
    """核对总账不变量（自测与页面展示共用）。"""
    with read_tx() as conn:
        t = conn.execute(
            "SELECT COALESCE(SUM(free_qty + locked_qty),0) AS q,"
            " COALESCE(SUM(locked_qty),0) AS l FROM tickets"
        ).fetchone()
        escrow = t["q"] // 2
        locked_in_orders = conn.execute(
            "SELECT COALESCE(SUM(qty_total - qty_filled - qty_cancelled),0) AS l"
            " FROM sell_orders WHERE status = 'open'"
        ).fetchone()["l"]
        free_coins = conn.execute(
            "SELECT COALESCE(SUM(free_coins),0) AS c FROM balances"
        ).fetchone()["c"]
        yes_total = conn.execute(
            "SELECT COALESCE(SUM(free_qty + locked_qty),0) AS q FROM tickets"
            " WHERE side = 'yes'"
        ).fetchone()["q"]
        no_total = conn.execute(
            "SELECT COALESCE(SUM(free_qty + locked_qty),0) AS q FROM tickets"
            " WHERE side = 'no'"
        ).fetchone()["q"]
        # 托管币不能简单用总票÷2：兑付销毁胜票后两边票份可能一奇一偶。
        # 精确口径：累计锁入量 − 已兑付兑回量，全部取自入账流水。
        locked_total = 0
        for r in conn.execute(
            "SELECT payload_json FROM events WHERE kind = 'coins_locked'"
        ).fetchall():
            locked_total += json.loads(r["payload_json"]).get("amount", 0)
        redeemed_total = conn.execute(
            "SELECT COALESCE(SUM(coins_paid),0) AS c FROM redemptions"
        ).fetchone()["c"]
        escrow = locked_total - redeemed_total
        # 确认结果前是/否票严格相等；兑付只销毁胜票，之后靠抵押币守恒核对。
        strict = (yes_total == no_total)
        # 抵押币守恒：当前托管 + 已兑回自由币 == 累计锁入总量。
        conserved = (escrow + free_coins == locked_total
                     and redeemed_total == free_coins)
        ok = (t["l"] == locked_in_orders and conserved
              and (strict or locked_in_orders == 0))
        return {
            "ok": ok,
            "escrow_coins": escrow,
            "locked_tickets": t["l"],
            "locked_in_open_orders": locked_in_orders,
            "free_coins": free_coins,
            "yes_total": yes_total,
            "no_total": no_total,
            "total_locked_ever": locked_total,
            "redeemed_total": redeemed_total,
            "conserved": conserved,
        }
