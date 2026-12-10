#!/usr/bin/env bash
# GYL 新服务探活：liveness 与 readiness 都必须返回 200。
set -Eeuo pipefail

PORT="${GYL_PORT:-6099}"
BASE="http://127.0.0.1:${PORT}"

curl -fsS --max-time 3 "$BASE/health/liveness" >/dev/null
curl -fsS --max-time 3 "$BASE/health/readiness" >/dev/null

echo "gylapi healthy on port $PORT"
