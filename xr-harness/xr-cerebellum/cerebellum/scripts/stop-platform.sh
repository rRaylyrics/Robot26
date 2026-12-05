#!/bin/bash
# 停止本机平台实例（默认端口 5006）
set -euo pipefail
PORT="${CEREBELLUM_PORT:-5006}"
PID="$(lsof -tiTCP:"$PORT" -sTCP:LISTEN || true)"
if [ -z "$PID" ]; then
  echo "[stop] $PORT 没有在跑"
  exit 0
fi
kill $PID
for _ in $(seq 1 20); do
  lsof -tiTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1 || { echo "[stop] $PORT 已停 (pid=$PID)"; exit 0; }
  sleep 0.3
done
echo "[stop] $PORT 仍在运行 (pid=$PID)" >&2
exit 1
