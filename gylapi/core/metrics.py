"""通用业务指标基础设施（Prometheus）。

任何模块只需一行声明即可注册指标，无需关心 prometheus_client 是否安装、
多进程聚合、重复注册等问题：

    from gylapi.core.metrics import get_counter, get_histogram

    REFRESH_TOTAL = get_counter("gyl_scs_refresh_total", "交接班刷新任务结果", ["status"])
    REFRESH_DURATION = get_histogram("gyl_scs_refresh_duration_seconds", "耗时")

约定：
- 指标名统一 ``gyl_<模块>_<名称>``，HTTP 层沿用历史名 ``gylapi_http_*``；
- 注册时可同时声明 ``display_name`` / ``description`` / ``unit`` / ``module``，
  由 /metrics-metadata 暴露给通用看板，不传则按指标名兜底翻译中文名；
- 同名指标返回同一对象（缓存），避免多次 import 触发重复注册 ValueError；
- prometheus_client 缺失时返回 no-op 对象，埋点调用照常执行但无副作用，
  业务代码无需 if 判断；埋点统一用 safe_inc / safe_observe / safe_set 包裹，
  指标异常绝不拖垮业务；
- 指标由 health.py 的 /metrics 暴露，多 worker 下由 MultiProcessCollector 聚合。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

try:
    from prometheus_client import REGISTRY, Counter, Gauge, Histogram
    from prometheus_client.registry import DuplicateTimeseries

    _PROM_AVAILABLE = True
except ImportError:  # pragma: no cover - 生产依赖锁中已包含
    REGISTRY = None  # type: ignore[assignment]
    Counter = Gauge = Histogram = None  # type: ignore[assignment]
    DuplicateTimeseries = Exception  # type: ignore[assignment,misc]
    _PROM_AVAILABLE = False


@dataclass(frozen=True)
class MetricMeta:
    """指标的中文展示元数据，由注册时声明，供看板统一读取。"""

    display_name: str
    description: str
    unit: str = ""
    module: str = "other"


# 常见指标词根的中文映射：未显式声明 display_name 时做兜底翻译。
_TOKEN_ZH = {
    "gyl": "", "gylapi": "", "scs": "交接班", "http": "HTTP", "demo": "示例",
    "requests": "请求", "request": "请求", "duration": "耗时", "seconds": "秒",
    "total": "总数", "count": "数量", "tasks": "任务", "task": "任务",
    "refresh": "刷新", "dept": "科室", "failures": "失败次数", "failure": "失败",
    "queue": "队列", "size": "长度", "status": "状态", "success": "成功",
    "failed": "失败", "queued": "已排队", "latency": "延迟", "errors": "错误",
}


def _auto_display_name(name: str) -> str:
    parts = [p for p in re.split(r"_+", name) if p]
    return " ".join(_TOKEN_ZH.get(p, p) for p in parts if _TOKEN_ZH.get(p, p)) or name


def _infer_module(name: str) -> str:
    match = re.match(r"^gylapi_([a-z0-9]+)_", name) or re.match(r"^gyl_([a-z0-9]+)_", name)
    return match.group(1) if match else "other"


def _infer_unit(name: str) -> str:
    if name.endswith("_seconds"):
        return "秒"
    if name.endswith("_total"):
        return "次"
    if name.endswith("_size"):
        return "个"
    return ""


class _NoOpChild:
    """no-op 子指标：与 prometheus child 同接口，依赖缺失时静默。"""

    def inc(self, amount: float = 1) -> None:
        return None

    def dec(self, amount: float = 1) -> None:
        return None

    def observe(self, amount: float) -> None:
        return None

    def set(self, value: float) -> None:
        return None


class _NoOpMetric(_NoOpChild):
    """no-op 顶层指标：labels() 返回自身，形成无副作用的链式调用。"""

    def labels(self, *labelvalues: str, **labelkwargs: str) -> _NoOpChild:
        return _NoOpChild()


# 同名指标缓存：key=(类型, 名称) -> 指标对象。
_REGISTRY: dict[tuple[str, str], Any] = {}
# 指标中文元数据：name -> MetricMeta，由 /metrics-metadata 暴露给看板。
_META: dict[str, MetricMeta] = {}


def _get(
    kind: str,
    name: str,
    documentation: str,
    labels: Iterable[str],
    *,
    display_name: str | None = None,
    description: str | None = None,
    unit: str | None = None,
    module: str | None = None,
    **kwargs: Any,
) -> Any:
    key = (kind, name)
    if key in _REGISTRY:
        return _REGISTRY[key]
    if not _PROM_AVAILABLE:
        metric: Any = _NoOpMetric()
    else:
        cls = {"counter": Counter, "histogram": Histogram, "gauge": Gauge}[kind]
        try:
            metric = cls(name, documentation, list(labels), **kwargs)
        except DuplicateTimeseries:
            # 测试 reset_for_tests() 只清本层缓存，prometheus 全局 registry 仍留有
            # 原对象；runpy 重复执行业务模块时复用它，避免重复注册把业务搞挂。
            existing = None
            if REGISTRY is not None:
                existing = getattr(REGISTRY, "_names_to_collectors", {}).get(name)
            if existing is None:
                raise
            metric = existing
    _REGISTRY[key] = metric
    _META[name] = MetricMeta(
        display_name=display_name or _auto_display_name(name),
        description=description or documentation,
        unit=unit if unit is not None else _infer_unit(name),
        module=module or _infer_module(name),
    )
    return metric


def get_counter(
    name: str,
    documentation: str,
    labels: Iterable[str] = (),
    *,
    display_name: str | None = None,
    description: str | None = None,
    unit: str | None = None,
    module: str | None = None,
) -> Any:
    """获取（或创建）Counter。同名返回同一对象，可安全地在多处 import。"""
    return _get(
        "counter", name, documentation, labels,
        display_name=display_name, description=description, unit=unit, module=module,
    )


def get_histogram(
    name: str,
    documentation: str,
    labels: Iterable[str] = (),
    buckets: Iterable[float] | None = None,
    *,
    display_name: str | None = None,
    description: str | None = None,
    unit: str | None = None,
    module: str | None = None,
) -> Any:
    """获取（或创建）Histogram。buckets 仅在首次创建时生效。"""
    kwargs: dict[str, Any] = {"buckets": list(buckets)} if buckets is not None else {}
    return _get(
        "histogram", name, documentation, labels,
        display_name=display_name, description=description, unit=unit, module=module,
        **kwargs,
    )


def get_gauge(
    name: str,
    documentation: str,
    labels: Iterable[str] = (),
    *,
    display_name: str | None = None,
    description: str | None = None,
    unit: str | None = None,
    module: str | None = None,
) -> Any:
    """获取（或创建）Gauge。"""
    return _get(
        "gauge", name, documentation, labels,
        display_name=display_name, description=description, unit=unit, module=module,
    )


def is_available() -> bool:
    """prometheus_client 是否可用（测试与降级路径用）。"""
    return _PROM_AVAILABLE


def registered_metrics() -> tuple[tuple[str, str], ...]:
    """已通过本层注册的指标清单，便于自检与文档生成。"""
    return tuple(_REGISTRY.keys())


def metric_metadata() -> dict[str, dict[str, str]]:
    """返回所有指标的中文展示元数据，供 /metrics-metadata 与看板使用。"""
    return {
        name: {
            "display_name": meta.display_name,
            "description": meta.description,
            "unit": meta.unit,
            "module": meta.module,
        }
        for name, meta in _META.items()
    }


def safe_inc(metric: Any, amount: float = 1, *, labels: Iterable[str] = ()) -> None:
    """旁路埋点：Counter 自增，任何异常都吞掉，绝不拖垮业务。"""
    try:
        target = metric.labels(*labels) if labels else metric
        target.inc(amount)
    except Exception:  # noqa: BLE001 - 指标是旁路
        pass


def safe_observe(metric: Any, amount: float, *, labels: Iterable[str] = ()) -> None:
    """旁路埋点：Histogram 采样。"""
    try:
        target = metric.labels(*labels) if labels else metric
        target.observe(amount)
    except Exception:  # noqa: BLE001
        pass


def safe_set(metric: Any, value: float, *, labels: Iterable[str] = ()) -> None:
    """旁路埋点：Gauge 赋值。"""
    try:
        target = metric.labels(*labels) if labels else metric
        target.set(value)
    except Exception:  # noqa: BLE001
        pass


def reset_for_tests() -> None:
    """仅供测试：清空注册表缓存。生产不要调用（会导致重复注册）。"""
    _REGISTRY.clear()
    _META.clear()
