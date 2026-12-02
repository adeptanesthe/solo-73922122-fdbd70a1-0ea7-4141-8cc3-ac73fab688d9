"""合成场景：100 户 × 100 笔 = 10,000 笔未结挂单。

每个账户锁入 600 枚抵押币（各得 600 份是票/否票），
再挂 50 笔是票卖单 + 50 笔否票卖单，每单 1~10 份。
单账户共挂出 2 × (50 单 × 均量 5.5 ≈ 275) 份 < 600，保证票份充足。

幂等：检测到已有 seed_ 账户即跳过。
可通过环境变量 PM_SEED_ACCOUNTS / PM_SEED_ORDERS_PER_SIDE 调整规模。
"""
from __future__ import annotations

import os
import random
import sys

from .db import connect, init_db
from . import services

ACCOUNTS = int(os.environ.get("PM_SEED_ACCOUNTS", "100"))
ORDERS_PER_SIDE = int(os.environ.get("PM_SEED_ORDERS_PER_SIDE", "50"))
LOCK_AMOUNT = int(os.environ.get("PM_SEED_LOCK_AMOUNT", "600"))


def seed(verbose: bool = True) -> dict:
    init_db()
    rng = random.Random(20261202)

    conn = connect()
    try:
        already = conn.execute(
            "SELECT COUNT(*) AS c FROM accounts WHERE account_id LIKE 'seed_%'"
        ).fetchone()["c"]
        if already:
            msg = f"检测到 {already} 个 seed_ 账户，合成场景已存在，跳过。"
            if verbose:
                print(msg)
            return {"skipped": True, "message": msg}

        conn.execute("BEGIN IMMEDIATE")
        try:
            order_count = 0
            for i in range(1, ACCOUNTS + 1):
                account_id = f"seed_{i:03d}"
                services.create_account(conn, account_id)
                services.lock_coins(conn, account_id, LOCK_AMOUNT)
                for side in ("yes", "no"):
                    for _ in range(ORDERS_PER_SIDE):
                        qty = rng.randint(1, 10)
                        services.place_sell_order(conn, account_id, side, qty)
                        order_count += 1
                if verbose and i % 20 == 0:
                    print(f"  ...已处理 {i}/{ACCOUNTS} 户，挂单 {order_count} 笔")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()

    summary = {"accounts": ACCOUNTS, "open_orders": order_count,
               "locked_coins_per_account": LOCK_AMOUNT}
    if verbose:
        print(f"合成场景完成：{ACCOUNTS} 户，未结挂单 {order_count} 笔。")
        print(summary)
    return summary


if __name__ == "__main__":
    try:
        seed()
    except Exception as exc:  # pragma: no cover - CLI 入口
        print(f"seed 失败: {exc}", file=sys.stderr)
        sys.exit(1)
