#!/usr/bin/env python3
"""并发入账测试：验证串行化下不会超卖、结果只能确认一次。

场景：
  1. 新卖家锁 100 枚，挂 100 份是票卖单；
     10 个买家并发各报 8 份（合计 80）→ 应全部成功；
     再 2 个买家并发各报 15 份（合计将达 110 > 100）→ 恰好 1 个被拒，绝不超卖。
  2. 10 个并发确认结果请求 → 恰好 1 个成功，其余 409。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.environ.get("PM_BASE_URL", "http://127.0.0.1:8000")
PREFIX = f"c{int(time.time())}"
FAIL = 0


def call(method: str, path: str, payload: dict | None = None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def check(name, cond, detail=""):
    global FAIL
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else f" {detail}"))
    if not cond:
        FAIL += 1


def main() -> int:
    seller = f"{PREFIX}_seller"
    call("POST", "/api/accounts", {"account_id": seller})
    call("POST", "/api/lock", {"account_id": seller, "amount": 100})
    _, body = call("POST", "/api/orders",
                   {"seller_id": seller, "side": "yes", "qty": 100})
    order_id = body["data"]["order_id"]

    buyers = [f"{PREFIX}_b{i}" for i in range(12)]
    for b in buyers:
        call("POST", "/api/accounts", {"account_id": b})

    print("[1] 并发报成交：10 × 8 份")
    with ThreadPoolExecutor(max_workers=10) as pool:
        results1 = list(pool.map(
            lambda b: call("POST", "/api/trades",
                           {"order_id": order_id, "buyer_id": b, "qty": 8}),
            buyers[:10]))
    ok1 = [r for r in results1 if r[0] == 200]
    check("10 笔并发成交全部成功", len(ok1) == 10, f"成功 {len(ok1)}")

    print("[2] 并发超额报成交：2 × 15 份（余量仅 20）")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results2 = list(pool.map(
            lambda b: call("POST", "/api/trades",
                           {"order_id": order_id, "buyer_id": b, "qty": 15}),
            buyers[10:]))
    codes2 = sorted(r[0] for r in results2)
    check("恰好一成一拒（200 + 400/409），无超卖",
          codes2 == [200, 400] or codes2 == [200, 409], str(codes2))
    _, order = call("GET", f"/api/orders/{order_id}")
    filled = order["data"]["qty_filled"]
    # 80 + 15 = 95，余量 5；第二笔 15 > 5 被拒，单据仍 open，绝不超卖。
    check("单据累计成交 95、余量 5、状态仍 open（无超卖）",
          filled == 95 and order["data"]["remaining"] == 5
          and order["data"]["status"] == "open",
          json.dumps(order["data"], ensure_ascii=False))
    _, acct = call("GET", f"/api/accounts/{seller}")
    check("卖家是票无负仓：95 份已转出，剩余 5 份仍锁定",
          acct["data"]["tickets"]["yes"] == {"free": 0, "locked": 5, "total": 5},
          json.dumps(acct["data"]["tickets"]["yes"]))

    print("[3] 并发确认结果：10 个请求只有 1 个生效")
    with ThreadPoolExecutor(max_workers=10) as pool:
        results3 = list(pool.map(
            lambda _: call("POST", "/api/resolve", {"winning_side": "yes"}),
            range(10)))
    codes3 = sorted(r[0] for r in results3)
    check("恰好 1 个 200、9 个 409",
          codes3.count(200) == 1 and codes3.count(409) == 9, str(codes3))

    print("[4] 并发兑付同一请求号：只能出账一次")
    target = buyers[0]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results4 = list(pool.map(
            lambda _: call("POST", "/api/redeem",
                           {"account_id": target, "request_no": f"{PREFIX}-X",
                            "side": "yes", "qty": 8}),
            range(8)))
    codes4 = sorted(r[0] for r in results4)
    check("同号并发兑付：1 个首次成功，其余幂等返回 200（原回执），无重复出账",
          codes4.count(200) == 8, str(codes4))
    _, acct = call("GET", f"/api/accounts/{target}")
    check("买家票仓与抵押币只出账一次（8 票销毁、8 币到账）",
          acct["data"]["tickets"]["yes"]["free"] == 0
          and acct["data"]["free_coins"] == 8,
          json.dumps(acct["data"], ensure_ascii=False))

    print(f"\n并发测试：{'全部通过' if FAIL == 0 else f'{FAIL} 项失败'}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
