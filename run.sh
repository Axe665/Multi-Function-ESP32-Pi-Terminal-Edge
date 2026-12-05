#!/usr/bin/env bash
# 本地跑起来：./run.sh  （默认空库；要演示数据加 EDGE_AUTOSEED=1）
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -f data/edge.db ] && [ "${EDGE_AUTOSEED:-0}" = "1" ]; then
  echo "空库 + EDGE_AUTOSEED=1，生成 7 天演示数据…"
  python3 -m edge.seed
fi
exec python3 -m uvicorn edge.main:app --host 0.0.0.0 --port "${PORT:-8001}"
