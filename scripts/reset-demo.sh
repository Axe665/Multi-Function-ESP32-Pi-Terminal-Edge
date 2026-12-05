#!/usr/bin/env bash
# 清掉本机边的演示库。边没有 is_demo 标记，无法只删演示行，只能整库重置。
# 真实设备/真实上报不要跑这个。
set -euo pipefail
cd "$(dirname "$0")/.."

DB="${EDGE_DB:-data/edge.db}"
if [ "${1:-}" != "--yes" ]; then
  echo "将删除 $DB（含 -wal/-shm）与 data/snapshots/。"
  read -r -p "确认输入 yes：" ans
  [ "$ans" = "yes" ] || { echo "已取消。"; exit 1; }
fi

rm -f "$DB" "$DB-wal" "$DB-shm"
rm -rf data/snapshots
echo "已删除本地库。要重新生成演示数据：EDGE_DEMO=1 EDGE_AUTOSEED=1 ./run.sh"
