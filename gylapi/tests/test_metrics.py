"""通用指标基础设施测试：任何模块可注册指标，同名复用，缺失依赖降级 no-op。"""

from __future__ import annotations

import importlib

import pytest

from gylapi.core import metrics


@pytest.fixture(autouse=True)
def _clean_registry():
    """每个用例前后清空注册表，避免 prometheus 全局 registry 重复注册。"""
    metrics.reset_for_tests()
    yield
    metrics.reset_for_tests()


def test_any_module_can_register_counter() -> None:
    """任意模块用 get_counter 一行注册，返回的 counter 可正常埋点。"""
    c = metrics.get_counter("gyl_demo_tasks_total", "示例模块任务数", ["status"])
    c.labels("success").inc()
    c.labels("success").inc()

    from prometheus_client import generate_latest

    text = generate_latest().decode()
    assert 'gyl_demo_tasks_total{status="success"} 2.0' in text


def test_same_name_returns_same_object() -> None:
    """同名指标多次获取返回同一实例，避免重复注册 ValueError。"""
    a = metrics.get_counter("gyl_demo_same_total", "doc")
    b = metrics.get_counter("gyl_demo_same_total", "another doc")
    assert a is b
    a.inc()
    assert metrics.registered_metrics() == (("counter", "gyl_demo_same_total"),)


def test_reget_after_reset_reuses_prometheus_collector() -> None:
    """清空本层缓存后重复注册同名指标应复用底层对象，不触发 DuplicateTimeseries。"""
    c = metrics.get_counter("gyl_demo_reuse_total", "doc")
    metrics.reset_for_tests()
    again = metrics.get_counter("gyl_demo_reuse_total", "doc")
    assert again is c


def test_histogram_and_gauge() -> None:
    """Histogram / Gauge 同样通过通用层注册并埋点。"""
    h = metrics.get_histogram("gyl_demo_duration_seconds", "耗时")
    g = metrics.get_gauge("gyl_demo_queue_size", "队列长度")
    h.observe(0.5)
    g.set(3)

    from prometheus_client import generate_latest

    text = generate_latest().decode()
    assert "gyl_demo_duration_seconds_count 1.0" in text
    assert "gyl_demo_queue_size 3.0" in text


def test_noop_when_prometheus_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """prometheus_client 缺失时返回 no-op 对象，业务埋点不抛异常。"""
    real_import = __import__

    def _fake_import(name, *args, **kwargs):  # type: ignore[no-untyped-def]
        if name == "prometheus_client":
            raise ImportError("simulated")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _fake_import)
    mod = importlib.reload(metrics)
    assert mod.is_available() is False
    c = mod.get_counter("gyl_demo_noop_total", "doc", ["status"])
    c.labels("ok").inc()  # 不抛异常
    h = mod.get_histogram("gyl_demo_noop_seconds", "doc")
    h.observe(1.0)
    assert mod.registered_metrics() == (
        ("counter", "gyl_demo_noop_total"),
        ("histogram", "gyl_demo_noop_seconds"),
    )
    # 恢复真实模块状态，避免污染后续用例
    monkeypatch.undo()
    importlib.reload(metrics)
