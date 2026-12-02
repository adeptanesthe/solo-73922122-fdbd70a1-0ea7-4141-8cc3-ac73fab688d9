"""SQLite 连接管理与建表脚本。

- WAL + busy_timeout：读不阻塞写，写仍由 SQLite 串行化。
- 应用层再用一把进程内写锁，配合单 gunicorn worker，保证
  “确认市场结果 / 报成交等按入账先后生效”。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

DB_PATH = os.environ.get("PM_DB_PATH", "/data/prediction.db")

_SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS accounts (
    account_id     TEXT PRIMARY KEY,
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 每个账户一行：free 为可自由使用的抵押币；抵押票对应的抵押币不记在此处，
-- 统一由 escrow_locked 总账保管，靠份数核对。
CREATE TABLE IF NOT EXISTS balances (
    account_id     TEXT PRIMARY KEY REFERENCES accounts(account_id),
    free_coins     INTEGER NOT NULL DEFAULT 0 CHECK (free_coins >= 0)
);

-- 票仓：side = yes / no；locked_* 是挂在未结卖单里的份数。
CREATE TABLE IF NOT EXISTS tickets (
    account_id        TEXT NOT NULL REFERENCES accounts(account_id),
    side              TEXT NOT NULL CHECK (side IN ('yes','no')),
    free_qty          INTEGER NOT NULL DEFAULT 0 CHECK (free_qty >= 0),
    locked_qty        INTEGER NOT NULL DEFAULT 0 CHECK (locked_qty >= 0),
    PRIMARY KEY (account_id, side)
);

CREATE TABLE IF NOT EXISTS sell_orders (
    order_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    seller_id        TEXT NOT NULL REFERENCES accounts(account_id),
    side             TEXT NOT NULL CHECK (side IN ('yes','no')),
    qty_total        INTEGER NOT NULL CHECK (qty_total > 0),
    qty_filled       INTEGER NOT NULL DEFAULT 0 CHECK (qty_filled >= 0),
    qty_cancelled    INTEGER NOT NULL DEFAULT 0 CHECK (qty_cancelled >= 0),
    status           TEXT NOT NULL DEFAULT 'open'
                     CHECK (status IN ('open','cancelled','filled','invalidated')),
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (qty_filled + qty_cancelled <= qty_total)
);

CREATE TABLE IF NOT EXISTS trades (
    trade_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id      INTEGER NOT NULL REFERENCES sell_orders(order_id),
    seller_id     TEXT NOT NULL REFERENCES accounts(account_id),
    buyer_id      TEXT NOT NULL REFERENCES accounts(account_id),
    side          TEXT NOT NULL CHECK (side IN ('yes','no')),
    qty           INTEGER NOT NULL CHECK (qty > 0),
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS events (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS market (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    winning_side    TEXT CHECK (winning_side IN ('yes','no')),
    resolved_seq    INTEGER,
    resolved_at     TEXT
);
INSERT OR IGNORE INTO market(id) VALUES (1);

-- 兑付回执（幂等键：账户 + 请求号）。
CREATE TABLE IF NOT EXISTS redemptions (
    redemption_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    request_no     TEXT NOT NULL,
    account_id     TEXT NOT NULL REFERENCES accounts(account_id),
    winning_side   TEXT NOT NULL CHECK (winning_side IN ('yes','no')),
    qty            INTEGER NOT NULL CHECK (qty > 0),
    content_hash   TEXT NOT NULL,
    coins_paid     INTEGER NOT NULL,
    event_seq      INTEGER NOT NULL,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (account_id, request_no)
);

CREATE INDEX IF NOT EXISTS idx_orders_status ON sell_orders(status);
CREATE INDEX IF NOT EXISTS idx_trades_order ON trades(order_id);
CREATE INDEX IF NOT EXISTS idx_tickets_account ON tickets(account_id);
"""

_write_lock = threading.Lock()


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db() -> None:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = connect()
    try:
        conn.executescript(_SCHEMA)
    finally:
        conn.close()


@contextmanager
def write_tx() -> Iterator[sqlite3.Connection]:
    """带进程锁的写事务：同一时刻只有一个入账操作进入。"""
    with _write_lock:
        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


@contextmanager
def read_tx() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()
