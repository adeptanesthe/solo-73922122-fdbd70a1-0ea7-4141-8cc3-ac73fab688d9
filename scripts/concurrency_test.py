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
          acct["data"]["tickets"]["yes"] == {"free": 0, "locked": 5,
                                             "offer_locked": 0, "total": 5},
          json.dumps(acct["data"]["tickets"]["yes"]))

    print("[3] 合并退币邀约并发：同一邀约只能成交一次、发单不会超锁（定局前）")
    maker = f"{PREFIX}_maker"
    taker = f"{PREFIX}_taker"
    call("POST", "/api/accounts", {"account_id": maker})
    call("POST", "/api/accounts", {"account_id": taker})
    call("POST", "/api/lock", {"account_id": maker, "amount": 10})
    call("POST", "/api/lock", {"account_id": taker, "amount": 10})
    _, body = call("POST", "/api/merge-offers",
                   {"offerer_id": maker, "invitee_id": taker,
                    "offerer_side": "yes", "pair_count": 4, "offerer_coins": 1})
    offer_id = body["data"]["offer_id"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results5 = list(pool.map(
            lambda _: call("POST", f"/api/merge-offers/{offer_id}/accept",
                           {"invitee_id": taker}),
            range(8)))
    codes5 = sorted(r[0] for r in results5)
    check("8 个并发接单：恰好 1 个 200，其余 409（同一邀约只成交一次）",
          codes5.count(200) == 1 and codes5.count(409) == 7, str(codes5))
    _, offer = call("GET", f"/api/merge-offers/{offer_id}")
    check("邀约状态为已成交且恰留一张退币回执",
          offer["data"]["status"] == "filled"
          and offer["data"]["receipt"] is not None
          and offer["data"]["receipt"]["pair_count"] == 4)
    _, m = call("GET", f"/api/accounts/{maker}")
    _, t = call("GET", f"/api/accounts/{taker}")
    check("成对销毁各 4 份、按约各得 1/3 枚，锁票不重复释放",
          m["data"]["tickets"]["yes"]["total"] == 6
          and t["data"]["tickets"]["no"]["total"] == 6
          and m["data"]["free_coins"] == 1 and t["data"]["free_coins"] == 3,
          json.dumps({"maker": m["data"], "taker": t["data"]}, ensure_ascii=False))
    # maker 剩余 6 份自由是票：8 个各锁 3 份的并发邀约，最多 2 个成功
    with ThreadPoolExecutor(max_workers=8) as pool:
        results6 = list(pool.map(
            lambda _: call("POST", "/api/merge-offers",
                           {"offerer_id": maker, "invitee_id": taker,
                            "offerer_side": "yes", "pair_count": 3,
                            "offerer_coins": 0}),
            range(8)))
    codes6 = sorted(r[0] for r in results6)
    check("8 个并发发单（各锁 3 份，自由仅 6）：恰好 2 个成功、6 个被拒，无超锁",
          codes6.count(200) == 2 and codes6.count(400) == 6, str(codes6))
    _, m = call("GET", f"/api/accounts/{maker}")
    check("发单后自由是票归零、邀约锁定恰为 6",
          m["data"]["tickets"]["yes"]["free"] == 0
          and m["data"]["tickets"]["yes"]["offer_locked"] == 6,
          json.dumps(m["data"]["tickets"]["yes"]))
    _, health = call("GET", "/api/health")
    check("并发邀约后总账不变量仍成立",
          health["data"]["ok"] is True, json.dumps(health["data"]))

    print("[4] 并发确认结果：10 个请求只有 1 个生效")
    with ThreadPoolExecutor(max_workers=10) as pool:
        results3 = list(pool.map(
            lambda _: call("POST", "/api/resolve", {"winning_side": "yes"}),
            range(10)))
    codes3 = sorted(r[0] for r in results3)
    check("恰好 1 个 200、9 个 409",
          codes3.count(200) == 1 and codes3.count(409) == 9, str(codes3))
    _, m = call("GET", f"/api/accounts/{maker}")
    check("定局先入账：待接邀约锁票批量归还（邀约锁定归零、自由是票恢复 6）",
          m["data"]["tickets"]["yes"]["offer_locked"] == 0
          and m["data"]["tickets"]["yes"]["free"] == 6,
          json.dumps(m["data"]["tickets"]["yes"]))

    print("[5] 并发兑付同一请求号：只能出账一次")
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
