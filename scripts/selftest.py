#!/usr/bin/env python3
"""端到端自测：对运行中的网站走 HTTP JSON API 演练完整业务。

用法：
  python -I scripts/selftest.py                 # 默认 http://127.0.0.1:8000
  PM_BASE_URL=http://127.0.0.1:8000 python -I scripts/selftest.py

检查点对应需求：
  1. 锁入铸造是票/否票；挂卖单锁票、撤余单解锁
  2. 按单号报成交，允许部分成交，票转给买家
  3. 确认结果只能一次；之后挂单/报成交停止；余单失效、已成交票归买家
  4. 胜票销毁兑付 1:1，败票兑零，超额兑付不改账
  5. 同号同内容重送返回原回执；改内容拒收
  6. 合成场景一万笔未结挂单存在；总账不变量恒成立
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("PM_BASE_URL", "http://127.0.0.1:8000")
PREFIX = f"t{int(time.time())}"

PASS = 0
FAIL = 0


def call(method: str, path: str, payload: dict | None = None,
         expect: tuple[int, ...] = (200,)) -> tuple[int, dict]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = resp.status
            body = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        status = exc.code
        body = json.loads(exc.read().decode())
    if status not in expect:
        raise AssertionError(f"{method} {path} 期望 {expect}，实得 {status}：{body}")
    return status, body


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name} {detail}")


def main() -> int:
    print(f"自测目标：{BASE}（账号前缀 {PREFIX}）")
    alice, bob, carol = f"{PREFIX}_alice", f"{PREFIX}_bob", f"{PREFIX}_carol"

    print("[0] 合成场景与确认前总账不变量")
    _, health0 = call("GET", "/api/health")
    check("确认前严格不变量：托管币=是票=否票，锁定票=未结单余量",
          health0["data"]["ok"], json.dumps(health0["data"]))
    _, open_orders = call("GET", "/api/orders?status=open&page_size=1")
    _, all_orders = call("GET", "/api/orders?page_size=1")
    # 新库首跑应为恰好 10000 笔未结；同一库重跑时因上次已确认结果，未结为 0、
    # 但 10000 笔历史订单仍在。两种情况都符合需求。
    check("合成场景：新库首跑 10,000 笔未结；重跑则 0 未结且历史订单仍 >= 10,000",
          (open_orders["data"]["total"] == 10000 and all_orders["data"]["total"] == 10000)
          or (open_orders["data"]["total"] == 0
              and all_orders["data"]["total"] >= 10000),
          f"open={open_orders['data']['total']} all={all_orders['data']['total']}")

    print("[1] 开户与锁入抵押币")
    call("POST", "/api/accounts", {"account_id": alice})
    call("POST", "/api/accounts", {"account_id": bob})
    call("POST", "/api/accounts", {"account_id": carol})
    _, body = call("POST", "/api/lock", {"account_id": alice, "amount": 100})
    check("锁 100 枚得 100 是票 + 100 否票",
          body["data"]["yes_shares"] == 100 and body["data"]["no_shares"] == 100)
    call("POST", "/api/lock", {"account_id": bob, "amount": 50})

    print("[2] 挂卖单（锁定票份）")
    _, body = call("POST", "/api/orders",
                   {"seller_id": alice, "side": "yes", "qty": 30})
    order1 = body["data"]["order_id"]
    _, body = call("POST", "/api/orders",
                   {"seller_id": alice, "side": "no", "qty": 20})
    order2 = body["data"]["order_id"]
    _, acct = call("GET", f"/api/accounts/{alice}")
    check("挂单后是票锁定 30、自由 70",
          acct["data"]["tickets"]["yes"]["locked"] == 30
          and acct["data"]["tickets"]["yes"]["free"] == 70)
    check("挂单后否票锁定 20、自由 80",
          acct["data"]["tickets"]["no"]["locked"] == 20
          and acct["data"]["tickets"]["no"]["free"] == 80)

    print("[3] 撤余单解锁")
    _, body = call("POST", f"/api/orders/{order2}/cancel")
    check("撤单返回解锁 20 份", body["data"]["unlocked_qty"] == 20)
    _, acct = call("GET", f"/api/accounts/{alice}")
    check("撤单后否票锁定归零、自由恢复 100",
          acct["data"]["tickets"]["no"]["locked"] == 0
          and acct["data"]["tickets"]["no"]["free"] == 100)
    call("POST", f"/api/orders/{order2}/cancel", expect=(409,))
    check("已撤单据拒绝再次撤销", True)

    print("[4] 报成交：部分成交，票转给买家")
    _, body = call("POST", "/api/trades",
                   {"order_id": order1, "buyer_id": bob, "qty": 12})
    check("首次成交 12 份，余单 18",
          body["data"]["qty"] == 12 and body["data"]["remaining_qty"] == 18
          and body["data"]["order_status"] == "open")
    _, body = call("POST", "/api/trades",
                   {"order_id": order1, "buyer_id": carol, "qty": 18})
    check("剩余 18 份全部成交后单据转 filled",
          body["data"]["remaining_qty"] == 0
          and body["data"]["order_status"] == "filled")
    _, bob_acct = call("GET", f"/api/accounts/{bob}")
    _, carol_acct = call("GET", f"/api/accounts/{carol}")
    _, alice_acct = call("GET", f"/api/accounts/{alice}")
    # bob 此前锁入过 50 枚，自带 50 份是票；买入 12 后应为 62
    check("买家 bob 持有 62 份是票（自带 50 + 买入 12）",
          bob_acct["data"]["tickets"]["yes"]["free"] == 62)
    check("买家 carol 持有 18 份是票",
          carol_acct["data"]["tickets"]["yes"]["free"] == 18)
    check("卖家是票 70 自由 + 0 锁定（30 已转出）",
          alice_acct["data"]["tickets"]["yes"]["free"] == 70
          and alice_acct["data"]["tickets"]["yes"]["locked"] == 0)
    call("POST", "/api/trades",
         {"order_id": order1, "buyer_id": bob, "qty": 1}, expect=(409,))
    check("全成单据再报成交被拒收", True)

    print("[5] 再挂一单，用于验证结果确认后余单失效")
    _, body = call("POST", "/api/orders",
                   {"seller_id": alice, "side": "no", "qty": 40})
    order3 = body["data"]["order_id"]

    print("[6] 确认市场结果（是票胜）")
    _, body = call("POST", "/api/resolve", {"winning_side": "yes"})
    invalidated = body["data"]["invalidated_orders"]
    check("确认结果返回失效余单数 >= 1", invalidated >= 1)
    call("POST", "/api/resolve", {"winning_side": "no"}, expect=(409,))
    check("结果只能定一次，重复确认被拒", True)
    call("POST", "/api/orders",
         {"seller_id": bob, "side": "yes", "qty": 1}, expect=(409,))
    check("结果确认后停止挂单", True)
    call("POST", "/api/trades",
         {"order_id": order3, "buyer_id": bob, "qty": 1}, expect=(409,))
    check("结果确认后停止报成交", True)
    _, order = call("GET", f"/api/orders/{order3}")
    check("未结余单状态变为 invalidated，余量归零",
          order["data"]["status"] == "invalidated"
          and order["data"]["remaining"] == 0)
    _, alice_acct = call("GET", f"/api/accounts/{alice}")
    check("失效单的 40 份否票解锁回卖家自由仓",
          alice_acct["data"]["tickets"]["no"]["locked"] == 0
          and alice_acct["data"]["tickets"]["no"]["free"] == 100)
    _, bob_acct = call("GET", f"/api/accounts/{bob}")
    check("已成的票仍归买家（bob 仍是 62 份是票，不受结果影响）",
          bob_acct["data"]["tickets"]["yes"]["free"] == 62)
    check("市场状态展示是票胜", bob_acct["data"]["winning_side"] == "yes")

    print("[7] 兑付：胜票 1:1，败票兑零，超额拒收不改账")
    req_no = f"{PREFIX}-R1"
    _, body = call("POST", "/api/redeem",
                   {"account_id": bob, "request_no": req_no,
                    "side": "yes", "qty": 10})
    first = body["data"]
    check("销毁 10 份胜票兑回 10 枚抵押币",
          first["coins_paid"] == 10 and first["idempotent"] is False)
    # bob 共 62 份胜票，兑付 10 后余 52；再兑 53 即超额
    _, bob_acct = call("GET", f"/api/accounts/{bob}")
    check("兑付后胜票余 52 份、自由抵押币 10",
          bob_acct["data"]["tickets"]["yes"]["free"] == 52
          and bob_acct["data"]["free_coins"] == 10)
    call("POST", "/api/redeem",
         {"account_id": bob, "request_no": f"{PREFIX}-R2",
          "side": "yes", "qty": 53}, expect=(400,))
    _, bob_acct = call("GET", f"/api/accounts/{bob}")
    check("超额兑付被拒收且账不变（仍 52 票 10 币）",
          bob_acct["data"]["tickets"]["yes"]["free"] == 52
          and bob_acct["data"]["free_coins"] == 10)
    call("POST", "/api/redeem",
         {"account_id": alice, "request_no": f"{PREFIX}-R3",
          "side": "no", "qty": 1}, expect=(400,))
    _, alice_acct = call("GET", f"/api/accounts/{alice}")
    check("败票兑零被拒收且账不变（否票仍 100、自由币 0）",
          alice_acct["data"]["tickets"]["no"]["free"] == 100
          and alice_acct["data"]["free_coins"] == 0)

    print("[8] 兑付幂等：同号同内容返回原回执；改内容拒收")
    _, body = call("POST", "/api/redeem",
                   {"account_id": bob, "request_no": req_no,
                    "side": "yes", "qty": 10})
    again = body["data"]
    check("同号同内容重送：返回同一回执号且标记 idempotent",
          again["idempotent"] is True
          and again["redemption_id"] == first["redemption_id"]
          and again["coins_paid"] == first["coins_paid"]
          and again["event_seq"] == first["event_seq"])
    _, bob_acct = call("GET", f"/api/accounts/{bob}")
    check("重送不重复出账（仍 52 票 10 币）",
          bob_acct["data"]["tickets"]["yes"]["free"] == 52
          and bob_acct["data"]["free_coins"] == 10)
    call("POST", "/api/redeem",
         {"account_id": bob, "request_no": req_no,
          "side": "yes", "qty": 11}, expect=(409,))
    call("POST", "/api/redeem",
         {"account_id": bob, "request_no": req_no,
          "side": "no", "qty": 10}, expect=(409,))
    check("同号改份数/改票种均被拒收", True)
    _, bob_acct = call("GET", f"/api/accounts/{bob}")
    check("被拒收后原回执对应的账不变（仍 52 票 10 币）",
          bob_acct["data"]["tickets"]["yes"]["free"] == 52
          and bob_acct["data"]["free_coins"] == 10)
    # 把剩余 52 份胜票全部兑完，验证终态：自由币 62，胜票归零
    call("POST", "/api/redeem",
         {"account_id": bob, "request_no": f"{PREFIX}-R4",
          "side": "yes", "qty": 52})
    _, bob_acct = call("GET", f"/api/accounts/{bob}")
    check("余票全部兑付：62 枚抵押币回到自由仓，胜票清零",
          bob_acct["data"]["tickets"]["yes"]["free"] == 0
          and bob_acct["data"]["free_coins"] == 62)

    print("[9] 兑付后总账守恒核对")
    _, health = call("GET", "/api/health")
    # 兑付销毁胜票后，是票减少；抵押币守恒：票对应托管币 + 已兑回自由币 = 累计锁入量
    total_coins = health["data"]["escrow_coins"] + health["data"]["free_coins"]
    check("抵押币总量守恒：托管币 + 已兑回自由币 = 累计锁入量",
          total_coins == health["data"]["total_locked_ever"]
          and health["data"]["conserved"] is True,
          json.dumps(health["data"]))
    check("健康检查 ok（锁定票=未结单余量且守恒成立）",
          health["data"]["ok"] is True, json.dumps(health["data"]))
    check("兑付后没有任何锁定票、没有未结挂单",
          health["data"]["locked_tickets"] == 0
          and health["data"]["locked_in_open_orders"] == 0)
    _, all_orders = call("GET", "/api/orders?page_size=1")
    check("历史订单总量仍 >= 10,000（失效单保留可查）",
          all_orders["data"]["total"] >= 10000,
          f"实得 {all_orders['data']['total']}")
    _, zero_open = call("GET", "/api/orders?status=open&page_size=1")
    check("确认结果后未结挂单为 0（余单一并失效）",
          zero_open["data"]["total"] == 0)

    print(f"\n结果：通过 {PASS} 项，失败 {FAIL} 项")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
