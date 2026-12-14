"""Gunicorn 配置（生产多 worker）。

关键点：关闭 gunicorn 默认 logging 配置，避免覆盖 gylapi 的 JSON formatter。
访问日志由 RequestContextMiddleware 统一输出；gunicorn 自身日志走 stderr，
由 start_gylapi.sh 的 `2>&1` 收进 gylapi-stdout.log，不再单独写 gunicorn.log。

指标多进程聚合：prometheus_client 默认 registry 是进程内内存，4 个 worker 各自
一份导致 /metrics 只看到命中 worker 的约 1/4 计数。启用官方 mmap 多进程模式：
环境变量必须在 worker import app（进而 import prometheus_client）之前设好，
各 worker 把指标写入共享 mmap 目录，由 /metrics 的 MultiProcessCollector 聚合。
"""

import os
from pathlib import Path

# 可由部署环境覆盖；start_gylapi.sh 注入，不在业务配置层加载
# （本文件在 master 启动期执行，此时 gylapi 统一配置尚未 import）。
_multiproc_dir = Path(
    os.getenv("GYL_PROMETHEUS_MULTIPROC_DIR", "/tmp/gylapi_prometheus_multiproc")
)
_multiproc_dir.mkdir(parents=True, exist_ok=True)
# master 启动时清空上次残留的 .db，避免死进程计数污染本次启动的指标。
for _stale in _multiproc_dir.glob("*.db"):
    try:
        _stale.unlink()
    except OSError:  # pragma: no cover - 清理失败不影响启动
        pass
os.environ["PROMETHEUS_MULTIPROC_DIR"] = str(_multiproc_dir)


def _selected_env() -> str:
    """读取当前环境名（master 启动期执行，此时 gylapi 统一配置尚未 import）。

    与 gyl_forward/config.py 的规则一致：外部 GYL_ENV > gyl.env.active > local。
    """
    raw = os.getenv("GYL_ENV", "").strip().lower()
    if raw:
        return raw
    _config_dir = Path(os.getenv("GYL_CONFIG_DIR", str(Path(__file__).resolve().parents[1] / "config")))
    try:
        for line in (_config_dir / "gyl.env.active").read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[len("export ") :].lstrip()
            if line.startswith("GYL_ENV=") and not line.startswith("#"):
                return line.split("=", 1)[1].strip().strip("'\"").lower()
    except OSError:
        pass
    return "local"


def on_starting(server) -> None:  # noqa: ANN001 - gunicorn 钩子签名
    """启动时把环境信息打一条到 gunicorn 自身日志（stderr → gylapi-stdout.log），业务日志不再逐行带 env。"""
    server.log.info(
        "gylapi startup env=%s bind=%s workers=%s",
        _selected_env(),
        bind,
        workers,
    )


def worker_init() -> None:
    """worker fork 后、加载 app 前再次确保环境变量就位（preload 场景也安全）。"""
    os.environ["PROMETHEUS_MULTIPROC_DIR"] = str(_multiproc_dir)


def worker_exit(server, worker) -> None:  # noqa: ANN001 - gunicorn 钩子签名
    """worker 退出时清理该进程的 live gauge 文件，避免陈旧指标被一直聚合。"""
    from prometheus_client import multiprocess

    multiprocess.mark_process_dead(worker.pid)


# 本地直跑默认 8083；生产由 start_gylapi.sh 注入 GYL_BIND=127.0.0.1:6099，
# 与 config/gyl.env.prod 的 GYL_FORWARD_TARGET、healthcheck.sh 默认端口保持一致。
bind = os.getenv("GYL_BIND", "127.0.0.1:8083")
workers = 4
worker_class = "uvicorn.workers.UvicornWorker"
worker_connections = 1000
timeout = 60
graceful_timeout = 30
keepalive = 5
max_requests = 2000
max_requests_jitter = 200
preload_app = False
accesslog = None
# gunicorn/uvicorn 自身日志（启动、worker 生命周期、未捕获 traceback）走 stderr，
# 由 start_gylapi.sh 的 `>> ... 2>&1` 收进 gylapi-stdout.log，不再单独写 gunicorn.log。
# 业务日志默认不写 stdout（GYL_LOG_STDOUT=off），因此 gylapi-stdout.log 只留进程级输出。
errorlog = "-"
loglevel = "info"

logconfig_dict = {
    "version": 1,
    "disable_existing_loggers": False,
    "root": {"level": "INFO", "handlers": []},
    # uvicorn.access 会经 UvicornWorker 打进 errorlog，与 gylapi 的
    # http_access 重复；这里显式关掉（业务访问日志由 middleware 统一输出）。
    "loggers": {
        "uvicorn.access": {"level": "WARNING", "propagate": False, "handlers": []},
        "uvicorn.error": {"level": "INFO", "propagate": False, "handlers": []},
    },
}
