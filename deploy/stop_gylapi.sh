#!/usr/bin/env bash
# GYL 新服务（gylapi）用户级停止：读 PID 文件，TERM 优雅退出。无需 sudo。
set -Eeuo pipefail

LOG_DIR="/home/gyl/ns_service/logs"
PID_FILE="${LOG_DIR}/gylapi_run.pid"

if [[ ! -f "$PID_FILE" ]]; then
  echo "PID 文件不存在，gylapi 可能未启动"
  exit 0
fi

PID="$(cat "$PID_FILE")"
if kill -0 "$PID" 2>/dev/null; then
  kill -TERM "$PID"
  for _ in $(seq 1 30); do
    kill -0 "$PID" 2>/dev/null || break
    sleep 1
  done
  if kill -0 "$PID" 2>/dev/null; then
    echo "优雅退出超时，强制杀掉 PID=$PID" >&2
    kill -KILL "$PID" 2>/dev/null || true
  fi
fi
rm -f "$PID_FILE"
echo "gylapi 已停止"
