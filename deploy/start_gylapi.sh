#!/usr/bin/env bash
# GYL 新服务（gylapi）用户级启动：nohup + gunicorn，无需 sudo/systemd。
# 单目录部署：项目根、配置、日志都在 /home/gyl/ns_service 下。
set -Eeuo pipefail

PROJECT_DIR="/home/gyl/ns_service"
PYTHON_BIN="/home/gyl/.conda/envs/312/bin/python"
LOG_DIR="${PROJECT_DIR}/logs"
PID_FILE="${LOG_DIR}/gylapi_run.pid"

mkdir -p "${LOG_DIR}/prometheus_multiproc"

cd "$PROJECT_DIR"
export GYL_CONFIG_DIR="${PROJECT_DIR}/config"
export GYL_LOG_DIR="${LOG_DIR}"
# 多 worker 指标聚合目录：必须在 gunicorn master 启动前设好，写进 env 文件不生效。
export GYL_PROMETHEUS_MULTIPROC_DIR="${LOG_DIR}/prometheus_multiproc"
# 线上监听端口：与 GYL_FORWARD_TARGET(http://127.0.0.1:6099) 和 healthcheck.sh 默认值一致。
# 本地直跑 gylapi.main 时不设此变量，回落 gunicorn_conf.py 默认 8083。
export GYL_BIND="127.0.0.1:6099"

if [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
  echo "gylapi 已在运行: PID=$(cat "$PID_FILE")"
  exit 0
fi

nohup "$PYTHON_BIN" -m gunicorn \
  --config "${PROJECT_DIR}/gylapi/gunicorn_conf.py" \
  gylapi.main:app >> "${LOG_DIR}/gylapi-stdout.log" 2>&1 &
echo $! > "$PID_FILE"
echo "gylapi 已启动: PID=$(cat "$PID_FILE")"
