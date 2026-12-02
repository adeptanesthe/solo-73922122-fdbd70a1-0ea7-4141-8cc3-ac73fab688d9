# 离线预测市场演练平台（Flask + SQLite）

单市场的离线预测市场演练：抵押币锁入铸造“是票/否票”，网页可挂卖单锁票、
撤余单解锁、按单号报成交（允许部分成交）；市场结果只能确认一次，确认后停止
挂单与报成交、余单全部失效，胜票可 1:1 销毁兑付抵押币，败票兑零。兑付请求
按“账户 + 请求号”幂等，同号改内容一律拒收。

持票人还可在定局前向另一户发**合并退币邀约**：每对由 1 份本方票和 1 份受邀户
的反向票组成，接单后两份票一并销毁、退回 1 枚托管币，按约定分到两户余额。

## 一键启动（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

首次启动会自动灌入合成场景：100 户 × 100 笔 = **10,000 笔未结挂单**
（数据在命名卷 `pm-data` 内，重复启动幂等跳过）。
不需要种子时设环境变量 `PM_AUTO_SEED=0`。

## 本地直接运行（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt
export PM_DB_PATH=./data/prediction.db
python3 -m app.seed                      # 灌 1 万笔未结挂单（可重复执行）
gunicorn --bind 127.0.0.1:8000 --workers 1 --threads 16 wsgi:app
```

## 业务规则与实现要点

| 需求 | 实现 |
| --- | --- |
| 每锁 1 枚抵押币得 1 份是票 + 1 份否票 | `services.lock_coins`，只铸造票、不记自由币；抵押币由总账托管口径核对 |
| 网页挂卖单锁票、撤余单解锁 | 挂单把 `free_qty` 转入 `locked_qty`；撤单把未成交余量转回 |
| 按单号报成交、允许部分成交 | `services.report_trade`，校验余量，卖家锁票转出、买家自由持票增加 |
| 确认结果与报成交按入账先后生效 | 所有写操作走进程写锁 + SQLite `BEGIN IMMEDIATE` 串行入账，`events.seq` 记录次序 |
| 结果只能定一次 | `market.winning_side` 为空才可确认，重复确认返回 409 |
| 确认后停止挂单/报成交 | 两个入口均先检查市场状态 |
| 余单一并失效、已成交票归买家 | 确认时所有 open 单置 `invalidated`，余量解锁回卖家；已成交部分不动 |
| 胜票每份兑 1 枚抵押币，败票兑零 | `services.redeem`，败票请求直接拒收且不改账 |
| 超额兑付不改账 | 票份不足时 `UPDATE ... WHERE free_qty >= ?` 命中 0 行即整体回滚 |
| 同号同内容重送返回原回执，改内容拒收 | `(account_id, request_no)` 唯一键 + 规范化 JSON 的 SHA-256 内容指纹 |
| 合并退币：发邀约即锁本方自由票，锁住的票不能再挂卖单 | `tickets.offer_locked_qty` 独立列；挂卖单只认 `free_qty`，条件 UPDATE 防超锁 |
| 每对 = 1 份是票 + 1 份否票，退 1 枚；两户分币非负且合计 = 对数 | 表级 `CHECK(offerer_coins + invitee_coins = pair_count)` + 服务层校验 |
| 发单人可撤回并解锁；受邀户票不够时邀约仍待接、账面照旧 | 撤回只认发单人；接单条件 UPDATE 命中 0 行即整体回滚，不写流水 |
| 同一邀约只成交一次，留一张退币回执 | `merge_offers.status` 置 `filled`，`merge_receipts.offer_id` 唯一 |
| 定局先入账：待接邀约当即作废、锁票归还、胜票立即可兑 | 定局事务用一条集合式 UPDATE 归还全部邀约锁票，**不逐张读写邀约行**；邀约物理保持 `open`，按市场状态惰性判废（页面显示“定局作废”） |
| 一万张待接邀约下定局/兑付仍为常数级操作 | 定局只扫 `tickets` 表（`WHERE offer_locked_qty > 0`），实测见“自测” |
| 总账核对计入邀约锁票与合并退币 | 托管币 = 累计锁入 − 胜票兑付 − 合并退币；锁票 = 未结单余量 + 有效待接邀约锁票 |
| 旧 SQLite 账本可续用 | `init_db` 检测旧 `tickets` 表缺列时自动 `ALTER TABLE` 补 `offer_locked_qty`（默认 0），新表 `CREATE TABLE IF NOT EXISTS` |

## 页面

- `/` 总览与操作区（开户/锁入/挂单/撤单/报成交/确认结果/兑付；含待接邀约数与账实核对）
- `/accounts` 按户核对：自由抵押币、托管币、是/否票的自由/挂单锁/邀约锁份数、合并退币已分回、可兑份数
- `/accounts/<id>` 单户票仓、**发合并退币邀约入口**、我发出/我受邀的邀约（接单/撤回按钮）、退币回执与兑付回执
- `/merge-offers`、`/merge-offers/<id>` 邀约列表（分页、按状态筛选）与详情；退币回执一览
- `/orders`、`/orders/<id>` 挂单列表（分页、按状态筛选）与成交明细
- `/trades` 成交记录；`/events` 入账流水（seq 即入账先后）

## JSON API（与网页表单共用同一服务层）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/accounts` | 开户（body: `account_id?`） |
| POST | `/api/lock` | 锁入抵押币（`account_id, amount`） |
| POST | `/api/orders` | 挂卖单（`seller_id, side=yes/no, qty`） |
| POST | `/api/orders/<id>/cancel` | 撤销余单 |
| POST | `/api/trades` | 报成交（`order_id, buyer_id, qty`，可部分） |
| POST | `/api/resolve` | 确认结果（`winning_side`，仅一次） |
| POST | `/api/redeem` | 兑付（`account_id, request_no, side, qty`） |
| POST | `/api/merge-offers` | 发合并退币邀约（`offerer_id, invitee_id, offerer_side, pair_count, offerer_coins`；受邀分币 = 对数 − 本方分币） |
| POST | `/api/merge-offers/<id>/accept` | 受邀户接单（`invitee_id`；自由反向票不足则 400 且邀约仍待接） |
| POST | `/api/merge-offers/<id>/cancel` | 发单人撤回并解锁（`requester_id`） |
| GET | `/api/merge-offers`、`/api/merge-offers/<id>`、`/api/merge-receipts` | 邀约列表/详情（含 `effective_status`：定局后 open 行显示 `void`）/退币回执 |
| GET | `/api/accounts/<id>`、`/api/orders`、`/api/orders/<id>`、`/api/health` | 查询/账实核对 |

网页表单走同路径的 `/web/...`（如 `/web/merge-offers`），出错回跳并 flash 提示。

## 自测

```bash
# 端到端（62 项：含锁票后挂单被拒、合并退币成对销毁/按约分币、
# 票不够仍待接、定局先入账邀约作废且锁票归还、兑付幂等、守恒核对等）
PM_BASE_URL=http://127.0.0.1:8000 python3 -I scripts/selftest.py
# 并发（串行化不超卖、结果确认只生效一次、同号并发兑付只出账一次、
# 同一邀约并发接单只成交一次、并发发单不超锁）
PM_BASE_URL=http://127.0.0.1:8000 python3 -I scripts/concurrency_test.py
# 规模：一万张待接邀约下定局与兑付均为常数级（不逐张读写邀约）
PM_DB_PATH=/tmp/merge_scale.db python3 -I scripts/merge_scale_test.py
```

## 数据模型（SQLite）

`accounts / balances / tickets / sell_orders / trades / redemptions /
merge_offers / merge_receipts / market / events`，建表语句见 `app/db.py`。
所有写操作同时追加一条 `events` 流水（新增 `merge_offer_created /
merge_offer_cancelled / merge_offer_filled / merge_offer_voided`），
便于审计与回放核对。旧库启动时自动迁移，无需手工导数据。
