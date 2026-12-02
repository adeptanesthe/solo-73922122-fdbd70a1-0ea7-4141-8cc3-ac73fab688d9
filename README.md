# 离线预测市场演练平台（Flask + SQLite）

单市场的离线预测市场演练：抵押币锁入铸造“是票/否票”，网页可挂卖单锁票、
撤余单解锁、按单号报成交（允许部分成交）；市场结果只能确认一次，确认后停止
挂单与报成交、余单全部失效，胜票可 1:1 销毁兑付抵押币，败票兑零。兑付请求
按“账户 + 请求号”幂等，同号改内容一律拒收。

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

## 页面

- `/` 总览与操作区（开户/锁入/挂单/撤单/报成交/确认结果/兑付）
- `/accounts` 按户核对：自由抵押币、托管币、是/否票自由与锁定份数、可兑份数
- `/accounts/<id>` 单户票仓与兑付回执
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
| GET | `/api/accounts/<id>`、`/api/orders`、`/api/orders/<id>`、`/api/health` | 查询/账实核对 |

## 自测

```bash
# 端到端（36 项：部分成交、确认结果、兑付重送/改内容拒收、守恒核对等）
PM_BASE_URL=http://127.0.0.1:8000 python3 -I scripts/selftest.py
# 并发（串行化不超卖、结果确认只生效一次、同号并发兑付只出账一次）
PM_BASE_URL=http://127.0.0.1:8000 python3 -I scripts/concurrency_test.py
```

## 数据模型（SQLite）

`accounts / balances / tickets / sell_orders / trades / redemptions / market / events`，
建表语句见 `app/db.py`。所有写操作同时追加一条 `events` 流水，便于审计与回放核对。
