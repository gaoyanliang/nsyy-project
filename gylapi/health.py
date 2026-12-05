"""GYL 服务健康检查与指标端点。

- liveness：只反映进程存活，不依赖外部服务，避免 DB 抖动引发无意义重启。
- readiness：反映是否可承接流量，支持注册 DB/Redis 等依赖探针；探针超时 2 秒。
- metrics：Prometheus 文本格式，指标由 RequestContextMiddleware 及各业务模块埋点。
- metrics-metadata：指标中文名称/含义/单位，供通用看板展示。
- dashboard：自包含 HTML 看板，定时抓同源 /metrics。
"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, Response
from fastapi.responses import FileResponse, JSONResponse

from .core.metrics import metric_metadata

try:
    from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest
    from prometheus_client.multiprocess import MultiProcessCollector
except ImportError:  # pragma: no cover - 生产依赖锁中已包含
    CONTENT_TYPE_LATEST = "text/plain; charset=utf-8"
    generate_latest = None  # type: ignore[assignment]
    CollectorRegistry = None  # type: ignore[assignment]
    MultiProcessCollector = None  # type: ignore[assignment]


def _metrics_registry():
    """多进程模式返回聚合所有 worker mmap 文件的 registry；否则返回默认 registry。

    gunicorn 通过 ``PROMETHEUS_MULTIPROC_DIR`` 启用多进程模式；单进程（本地
    uvicorn 直跑、pytest）不设该变量，走 prometheus_client 默认全局 registry。
    """
    mp_dir = os.getenv("PROMETHEUS_MULTIPROC_DIR")
    if not mp_dir or not os.path.isdir(mp_dir):
        return None  # 调用方用默认 registry
    registry = CollectorRegistry()
    MultiProcessCollector(registry, path=mp_dir)
    return registry

SERVICE_NAME = os.getenv("GYL_SERVICE_NAME", "gylapi")
SERVICE_ENV = os.getenv("GYL_ENV", "unknown")
STARTED_AT = time.time()

PROBE_TIMEOUT_SECONDS = 2.0


@dataclass
class ProbeResult:
    name: str
    ok: bool
    detail: str = ""
    latency_ms: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "detail": self.detail,
            "latency_ms": self.latency_ms,
        }


Probe = Callable[[], Awaitable[ProbeResult] | ProbeResult]


class ReadinessRegistry:
    """可插拔的就绪探针注册表。阶段 1 接入 DB/Redis 后在此注册。"""

    def __init__(self) -> None:
        self._probes: dict[str, Probe] = {}

    def register(self, name: str, probe: Probe) -> None:
        self._probes[name] = probe

    def unregister(self, name: str) -> None:
        self._probes.pop(name, None)

    async def check(self) -> tuple[bool, list[ProbeResult]]:
        results: list[ProbeResult] = []
        for name, probe in self._probes.items():
            started = time.perf_counter()
            try:
                value = await asyncio.to_thread(probe)
                if asyncio.iscoroutine(value):
                    value = await asyncio.wait_for(value, timeout=PROBE_TIMEOUT_SECONDS)
                result = value
                result.latency_ms = round((time.perf_counter() - started) * 1000, 2)
            except asyncio.TimeoutError:
                result = ProbeResult(name, False, "probe timeout")
            except Exception as exc:  # 探针自身异常不得导致 readiness 端点 500
                result = ProbeResult(name, False, f"{type(exc).__name__}: {exc}")
            results.append(result)
        return all(item.ok for item in results), results


readiness_registry = ReadinessRegistry()
router = APIRouter(tags=["observability"])


@router.get("/health/liveness", include_in_schema=False)
async def liveness() -> dict[str, Any]:
    return {
        "status": "alive",
        "service": SERVICE_NAME,
        "env": SERVICE_ENV,
        "pid": os.getpid(),
        "uptime_seconds": round(time.time() - STARTED_AT, 2),
    }


@router.get("/health/readiness", include_in_schema=False)
async def readiness() -> Response:
    ok, results = await readiness_registry.check()
    payload = {
        "status": "ready" if ok else "not_ready",
        "service": SERVICE_NAME,
        "env": SERVICE_ENV,
        "checks": [item.as_dict() for item in results],
    }
    return JSONResponse(status_code=200 if ok else 503, content=payload)


@router.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    if generate_latest is None:
        return Response(
            content="prometheus_client not installed\n",
            status_code=503,
            media_type="text/plain; charset=utf-8",
        )
    registry = _metrics_registry()
    return Response(
        content=generate_latest(registry) if registry is not None else generate_latest(),
        media_type=CONTENT_TYPE_LATEST,
    )


@router.get("/metrics-metadata", include_in_schema=False)
async def metrics_metadata() -> JSONResponse:
    """返回指标中文名称、含义与单位；看板自动读取，无需硬编码。"""
    return JSONResponse(content=metric_metadata())


_DASHBOARD_HTML = Path(__file__).resolve().parent / "static" / "dashboard.html"


@router.get("/dashboard", include_in_schema=False)
async def dashboard() -> Response:
    """自包含指标看板：页面定时抓同源 /metrics，历史存浏览器 localStorage。

    不依赖 Grafana / Prometheus 服务；页面与 /metrics 同源，避免跨域配置。
    """
    if not _DASHBOARD_HTML.is_file():
        return Response(
            content="dashboard.html not found\n",
            status_code=404,
            media_type="text/plain; charset=utf-8",
        )
    return FileResponse(_DASHBOARD_HTML, media_type="text/html; charset=utf-8")
