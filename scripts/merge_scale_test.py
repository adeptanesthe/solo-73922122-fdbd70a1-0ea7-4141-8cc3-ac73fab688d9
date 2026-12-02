#!/usr/bin/env python3
"""规模自测：一万张待接合并退币邀约下，定局与兑付不逐张处理邀约。

直接对服务层 + 临时 SQLite 库执行（不走 HTTP），验证需求：
  1. 连续发出 10,000 张待接邀约，每张锁住 1 份本方自由票；
  2. 定局耗时与邀约数量无关（单条集合式 UPDATE 归还全部邀约锁票，
     不读取/改写任何邀约行，邀约物理状态保持 open、逻辑判废）；
  3. 锁票全部回到自由仓，胜票立即可全额兑付；
  4. 定局前后总账不变量恒成立。

用法：
  PM_DB_PATH=/tmp/merge_scale.db python3 -I scripts/merge_scale_test.py
"""
from __future__ import annotations

import os
import sys
import time

N = int(os.environ.get("PM_MERGE_SCALE", "10000"))
# 必须在导入 app.db 之前设定，模块加载时即读取该环境变量。
os.environ["PM_DB_PATH"] = os.environ.get("PM_DB_PATH", "/tmp/merge_scale.db")
DB = os.environ["PM_DB_PATH"]
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import queries, services  # noqa: E402
from app.db import init_db, write_tx  # noqa: E402


def main() -> int:
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(DB + suffix)
        except FileNotFoundError:
            pass
    init_db()
    print(f"规模目标：{N} 张待接邀约（库 {DB}）")

    t0 = time.time()
    with write_tx() as conn:
        services.create_account(conn, "scale_maker")
        services.create_account(conn, "scale_taker")
        services.lock_coins(conn, "scale_maker", N)
        services.lock_coins(conn, "scale_taker", N)
        for _ in range(N):
            services.create_merge_offer(
                conn, "scale_maker", "scale_taker", "yes", 1, 0
            )
    t1 = time.time()
    print(f"[1] 发出 {N} 张待接邀约并锁票，耗时 {t1 - t0:.2f}s")

    inv = queries.verify_invariants()
    assert inv["ok"], inv
    assert inv["locked_in_open_offers"] == N
    assert inv["offer_locked_tickets"] == N
    maker = queries.get_account("scale_maker")
    assert maker["tickets"]["yes"]["offer_locked"] == N
    assert maker["tickets"]["yes"]["free"] == 0
    print(f"[2] 定局前不变量通过：邀约锁票 {inv['offer_locked_tickets']} 份")

    t2 = time.time()
    with write_tx() as conn:
        services.resolve_market(conn, "yes")
    t3 = time.time()
    print(f"[3] 定局耗时 {1000 * (t3 - t2):.1f} ms（未逐张读取/改写邀约）")
    assert (t3 - t2) < 1.0, "定局耗时异常，疑似逐张处理邀约"

    # 邀约行零改写：物理 open 数不变，有效状态惰性判为 void。
    offers = queries.list_merge_offers(status="open", page=1, page_size=5)
    assert offers["total"] == N
    assert all(r["effective_status"] == "void" for r in offers["rows"])
    inv = queries.verify_invariants()
    assert inv["ok"], inv
    assert inv["locked_in_open_offers"] == 0
    assert inv["offer_locked_tickets"] == 0
    maker = queries.get_account("scale_maker")
    assert maker["tickets"]["yes"] == {
        "free": N, "locked": 0, "offer_locked": 0, "total": N
    }
    assert maker["redeemable_qty"] == N
    print(f"[4] {N} 张邀约物理行保留、逻辑作废；锁票全部归还、胜票立即可兑")

    t4 = time.time()
    with write_tx() as conn:
        services.redeem(conn, "scale_maker", "scale-redeem-1", "yes", N)
    t5 = time.time()
    inv = queries.verify_invariants()
    assert inv["ok"], inv
    maker = queries.get_account("scale_maker")
    assert maker["tickets"]["yes"]["free"] == 0
    assert maker["free_coins"] == N
    print(f"[5] {N} 份胜票一次性兑付耗时 {1000 * (t5 - t4):.1f} ms，"
          f"总账不变量通过：{inv}")
    print("规模自测通过 ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
