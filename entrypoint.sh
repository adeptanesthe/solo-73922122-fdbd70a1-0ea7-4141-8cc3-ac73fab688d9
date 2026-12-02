#!/bin/sh
set -e

# 首次启动可自动灌入一万笔未结挂单的合成场景（幂等）。
if [ "${PM_AUTO_SEED:-1}" = "1" ]; then
  python -m app.seed
fi

# 单 worker + 多线程：写操作由进程内写锁 + SQLite BEGIN IMMEDIATE 串行化，
# 保证确认结果与报成交严格按入账先后生效。
exec gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 16 \
  --access-logfile - --error-logfile - wsgi:app
