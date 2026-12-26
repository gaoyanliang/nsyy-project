"""阶段 0 可观测性冒烟测试。"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from gylapi.core.context import reset_request_id, set_request_id
from gylapi.core.logging import JsonFormatter, LogConfig, TextFormatter, _sanitize
from gylapi.health import ProbeResult, readiness_registry
from gylapi.main import create_app


def test_devtools_probe_404_log_suppressed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Chrome DevTools 自动探测的 404 不记日志，普通 404 仍照常记录。"""
    from gylapi.core.logging import is_ignored_probe_path

    assert is_ignored_probe_path("/.well-known/appspecific/com.chrome.devtools.json")
    assert is_ignored_probe_path("/content.css.map")
    assert is_ignored_probe_path("/sidebar.css.map")
    assert not is_ignored_probe_path("/no-such-api")
    assert not is_ignored_probe_path("")

    client = TestClient(create_app())
    probes = (
        "/.well-known/appspecific/com.chrome.devtools.json",
        "/content.css.map",
        "/sidebar.css.map",
    )
    with caplog.at_level(logging.INFO):
        for path in probes:
            assert client.get(path).status_code == 404
    events = [getattr(r, "event", "") for r in caplog.records]
    assert "http_error" not in events
    assert "http_access_failed" not in events

    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert client.get("/no-such-api-for-test").status_code == 404
    events = [getattr(r, "event", "") for r in caplog.records]
    assert "http_error" in events
    assert "http_access_failed" in events


def test_liveness_and_request_id_header() -> None:
    client = TestClient(create_app())
    response = client.get("/health/liveness")
    assert response.status_code == 200
    assert response.json()["status"] == "alive"
    assert response.headers["x-request-id"]

    response = client.get("/health/liveness", headers={"X-Request-Id": "canary-001"})
    assert response.headers["x-request-id"] == "canary-001"


def test_invalid_request_id_is_replaced() -> None:
    client = TestClient(create_app())
    response = client.get("/health/liveness", headers={"X-Request-Id": "bad id!"})
    assert response.status_code == 200
    assert response.headers["x-request-id"] != "bad id!"


def test_readiness_ok_and_not_ready() -> None:
    client = TestClient(create_app())
    assert client.get("/health/readiness").json()["status"] == "ready"

    readiness_registry.register("fake_db", lambda: ProbeResult("fake_db", False, "down"))
    try:
        response = client.get("/health/readiness")
        assert response.status_code == 503
        assert response.json()["checks"][0]["name"] == "fake_db"
    finally:
        readiness_registry.unregister("fake_db")


def test_metrics_endpoint() -> None:
    client = TestClient(create_app())
    client.get("/health/liveness")
    response = client.get("/metrics")
    assert response.status_code == 200
    assert "gylapi_http_requests_total" in response.text


def test_json_log_formatter_is_minimal_and_sanitizes() -> None:
    token = set_request_id("req-42")
    try:
        formatter = JsonFormatter(LogConfig(service_name="gylapi", env="test"), "host-1")
        record = logging.LogRecord(
            name="gylapi.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="hello password=%s",
            args=("plain-text",),
            exc_info=None,
        )
        record.password = "<test-value>"
        record.nested = {"token": "<test-value>", "safe": "ok"}
        payload = json.loads(formatter.format(record))
        # 固定字段 ts/level/message；message（错误原因载体）compact 下也输出，
        # request_id/env/pid 不再逐行打印；INFO 不带 location。
        assert set(payload) == {"ts", "level", "message", "password", "nested"}
        assert payload["level"] == "INFO"
        assert payload["message"] == "hello password=***"
        # ts 本地时间 YYYY-MM-DD HH:MM:SS，无 T/时区/微秒
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", payload["ts"])
        assert payload["password"] == "***"
        assert payload["nested"]["token"] == "***"
        assert payload["nested"]["safe"] == "ok"
    finally:
        reset_request_id(token)


def test_json_log_full_mode_and_error_location() -> None:
    """关闭精简时恢复全字段；WARNING+ 精简模式带 message + location 定位串。"""
    formatter = JsonFormatter(
        LogConfig(service_name="gylapi", env="test", compact=False), "host-1"
    )
    record = logging.LogRecord(
        name="gylapi.test", level=logging.INFO, pathname=__file__, lineno=7,
        msg="hello", args=(), exc_info=None,
    )
    full = json.loads(formatter.format(record))
    assert full["service"] == "gylapi"
    assert full["logger"] == "gylapi.test"
    assert full["message"] == "hello"
    assert full["host"] == "host-1"

    compact_formatter = JsonFormatter(
        LogConfig(service_name="gylapi", env="test", compact=True), "host-1"
    )
    err = logging.LogRecord(
        name="gylapi.test", level=logging.ERROR, pathname=__file__, lineno=9,
        msg="boom", args=(), exc_info=None, func="test_json_log_full_mode_and_error_location",
    )
    compact = json.loads(compact_formatter.format(err))
    # message 是错误原因载体，compact 下也必须输出；定位合并成 location 一个字段。
    assert compact["message"] == "boom"
    assert compact["location"].endswith("gylapi/tests/test_observability.py:9 test_json_log_full_mode_and_error_location")
    assert "event" not in compact and "module" not in compact and "func" not in compact and "line" not in compact


def test_log_config_explicit_formats(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GYL_LOG_CONSOLE_FORMAT", "json")
    monkeypatch.setenv("GYL_LOG_FILE_FORMAT", "text")
    config = LogConfig.from_env()
    assert config.console_format == "json"
    assert config.file_format == "text"


def test_log_config_compact_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """GYL_LOG_COMPACT 默认 on，off 可恢复全字段。"""
    monkeypatch.delenv("GYL_LOG_COMPACT", raising=False)
    assert LogConfig.from_env().compact is True
    monkeypatch.setenv("GYL_LOG_COMPACT", "off")
    assert LogConfig.from_env().compact is False


def test_log_config_stdout_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """业务日志默认不写 stdout（与 gylapi-stdout.log 职责分离）。"""
    monkeypatch.delenv("GYL_LOG_STDOUT", raising=False)
    monkeypatch.delenv("GYL_LOG_MAX_BYTES", raising=False)
    config = LogConfig.from_env()
    assert config.stdout is False
    assert config.max_bytes == 50 * 1024 * 1024  # 50MB
    monkeypatch.setenv("GYL_LOG_STDOUT", "on")
    assert LogConfig.from_env().stdout is True
    monkeypatch.setenv("GYL_LOG_STDOUT", "off")
    assert LogConfig.from_env().stdout is False


def test_log_config_legacy_json_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GYL_LOG_JSON", "false")
    config = LogConfig.from_env()
    assert config.console_format == "text"
    assert config.file_format == "text"


def test_text_formatter_is_compact_and_sanitizes() -> None:
    token = set_request_id("req-text")
    try:
        formatter = TextFormatter(LogConfig(service_name="gylapi", env="test"))
        record = logging.LogRecord(
            name="gylapi.access",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="http_access",
            args=(),
            exc_info=None,
        )
        record.event = "http_access"
        record.status = 200
        record.duration_ms = 12.34
        record.method = "GET"
        record.path = "/health/liveness"
        record.password = "<must-not-appear>"
        line = formatter.format(record)
        assert "[req-text] http_access" in line
        assert "status=200" in line
        assert "duration_ms=12.34" in line
        assert "password=***" in line
        assert "<must-not-appear>" not in line
        assert "\n" not in line
    finally:
        reset_request_id(token)


def test_sanitize_recursion_limit() -> None:
    value: dict = {"level": 0}
    cursor = value
    for i in range(10):
        cursor["child"] = {"level": i + 1}
        cursor = cursor["child"]
    assert "<truncated>" in json.dumps(_sanitize(value))


def test_access_user_agent_label_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    """访问日志 UA 默认压成短标识，full/off 可按需切换，避免整串刷屏。"""
    from gylapi.middleware import _ua_label

    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/146.0.0.0 Safari/537.36"

    monkeypatch.setenv("GYL_LOG_ACCESS_UA", "short")
    assert _ua_label(ua) == "chrome/146.0.0.0"

    monkeypatch.setenv("GYL_LOG_ACCESS_UA", "full")
    assert _ua_label(ua) == ua

    monkeypatch.setenv("GYL_LOG_ACCESS_UA", "off")
    assert _ua_label(ua) == ""

    monkeypatch.setenv("GYL_LOG_ACCESS_UA", "short")
    assert _ua_label("") == ""
    assert len(_ua_label("SomeUnknownAgent/1.2.3")) <= 40


def test_current_path_contextvar_set_and_reset() -> None:
    """middleware 设置的当前路径 contextvar 必须成对 reset，不泄漏到下一个请求。"""
    from gylapi.core.context import (
        get_current_path,
        reset_current_path,
        set_current_path,
    )

    assert get_current_path() == ""
    token = set_current_path("/scs/shift_data")
    try:
        assert get_current_path() == "/scs/shift_data"
    finally:
        reset_current_path(token)
    assert get_current_path() == ""


def test_success_request_is_silent_but_failure_logs_raw_params(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """成功请求不打访问日志；code=50000 的失败请求才打，且原样打印入参、只留 path。"""
    from fastapi import Body, FastAPI, Request

    from gylapi.middleware import RequestContextMiddleware

    app = FastAPI()
    fail_mode = {"on": False}

    @app.post("/scs/shift_data_by_key")
    def fake_shift_data_by_key(payload: dict = Body(...), request: Request = None) -> dict:  # type: ignore[assignment]
        # 声明 body 参数，确保 middleware 的 receive_wrapper 能捕获到请求体。
        if fail_mode["on"]:
            return {"code": 50000, "res": "boom"}
        return {"code": 20000, "data": payload}

    app.add_middleware(RequestContextMiddleware)
    monkeypatch.setenv("GYL_LOG_ACCESS_BODY", "on")

    payload = {
        "dept_id": 100,
        "patient_name": "张三",
        "patient_id": "12345678",
        "password": "secret123",
        "time_slot": "08:00-16:00",
    }
    url = "/scs/shift_data_by_key?shift_date=2026-12-04"

    def _access_records() -> list[Any]:
        return [r for r in caplog.records if getattr(r, "event", "") == "http_access_failed"]

    with caplog.at_level(logging.WARNING, logger="gylapi.access"):
        client = TestClient(app)
        assert client.post(url, json=payload).status_code == 200
    assert _access_records() == [], "成功请求不应打印访问日志"

    fail_mode["on"] = True
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="gylapi.access"):
        response = client.post(url, json=payload)
    assert response.status_code == 200  # 旧契约失败仍是 HTTP 200

    access = _access_records()
    assert access, "code=50000 必须打失败访问日志"
    record = access[-1]
    assert getattr(record, "levelname", "") == "WARNING"
    assert getattr(record, "path", "") == "/scs/shift_data_by_key"
    assert getattr(record, "business_code", "") == 50000
    assert getattr(record, "business_msg", "") == "boom", "失败访问日志须带业务报错文案 res"
    assert not hasattr(record, "route"), "route 与 path 重复，不应再输出"
    assert not hasattr(record, "request_id") and not hasattr(record, "client_ip")
    assert not hasattr(record, "user_agent") and not hasattr(record, "pid")

    params = getattr(record, "params", None)
    assert isinstance(params, dict)
    assert params["dept_id"] == 100
    assert params["shift_date"] == "2026-12-04"  # query string 也合并进来
    assert params["patient_name"] == "张三"  # 业务数据原样打印，不脱敏
    assert params["patient_id"] == "12345678"  # 长数字原样打印
    assert params["password"] == "secret123"  # 原始入参不脱敏
    assert params["time_slot"] == "08:00-16:00"  # 普通字段保留


def test_access_log_body_can_be_disabled_on_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """失败请求在 GYL_LOG_ACCESS_BODY=off 时不打印 params。"""
    from fastapi import FastAPI

    from gylapi.middleware import RequestContextMiddleware

    app = FastAPI()

    @app.get("/ping")
    def ping() -> dict:
        return {"code": 50000, "res": "boom"}

    app.add_middleware(RequestContextMiddleware)
    monkeypatch.setenv("GYL_LOG_ACCESS_BODY", "off")

    with caplog.at_level(logging.WARNING, logger="gylapi.access"):
        TestClient(app).get("/ping?secret_token=abc")

    access = [r for r in caplog.records if getattr(r, "event", "") == "http_access_failed"]
    assert access
    assert not hasattr(access[-1], "params"), "关闭后不应有 params 字段"


def test_access_log_business_msg_from_compact_contract(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """康复等 compact 契约（无 data/res 字段顺序差异）失败时也能带出 res 文案。"""
    import logging

    from fastapi import FastAPI

    from gylapi.middleware import RequestContextMiddleware

    app = FastAPI()

    @app.get("/rehab/forms/bootstrap")
    def fake_bootstrap() -> dict:
        return {"code": 50000, "res": "操作人「admin」不是康复管理员"}

    app.add_middleware(RequestContextMiddleware)

    with caplog.at_level(logging.WARNING, logger="gylapi.access"):
        TestClient(app).get("/rehab/forms/bootstrap")

    access = [r for r in caplog.records if getattr(r, "event", "") == "http_access_failed"]
    assert access
    assert getattr(access[-1], "business_code", "") == 50000
    assert getattr(access[-1], "business_msg", "") == "操作人「admin」不是康复管理员"


def test_scs_public_error_business_silent_system_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_public_error：业务可预期错误不打 ERROR；真系统异常照打（带 path + 原因）。"""
    from gylapi.api.legacy import BusinessError
    from gylapi.api.shift_change import router as scs_router

    messages: list[str] = []

    class _CaptureLogger:
        def error(self, msg: str, *args: Any) -> None:
            messages.append(msg % args if args else msg)

    monkeypatch.setattr(scs_router, "logger", _CaptureLogger())
    monkeypatch.setattr(scs_router, "get_current_path", lambda: "/scs/shift_data")

    # 业务可预期错误：文案仍回前端，但不打 ERROR 刷屏。
    public = scs_router._public_error(BusinessError("患者 张三 信息未完善"))
    assert public == "患者信息未完善，请完善患者信息后再进行签名"
    assert messages == [], "业务可预期错误不应打 ERROR"

    # 真系统异常：完整记录，含 path 与报错原因，便于定位。
    public = scs_router._public_error(RuntimeError("DB connection lost"))
    assert public == "DB connection lost"
    assert len(messages) == 1
    assert "path=/scs/shift_data" in messages[0]
    assert "scs_request_failed" in messages[0]
    assert "DB connection lost" in messages[0]


def test_expected_business_failure_skips_access_log_and_hides_header(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """带 expected 标记的 code=50000：不打 http_access_failed，且内部头不暴露给前端。"""
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse

    from gylapi.middleware import RequestContextMiddleware

    app = FastAPI()

    @app.get("/scs/expected-fail")
    def expected_fail() -> JSONResponse:
        return JSONResponse(
            status_code=200,
            content={"code": 50000, "res": "上一班未归档，请先归档"},
            headers={"x-gyl-expected-failure": "1"},
        )

    app.add_middleware(RequestContextMiddleware)

    with caplog.at_level(logging.WARNING, logger="gylapi.access"):
        resp = TestClient(app).get("/scs/expected-fail")

    assert resp.status_code == 200
    assert resp.json()["code"] == 50000
    assert "x-gyl-expected-failure" not in resp.headers, "内部标记头不应暴露给客户端"
    access = [r for r in caplog.records if getattr(r, "event", "") == "http_access_failed"]
    assert access == [], "业务可预期错误不应打失败访问日志"


# ---------- 多 worker 指标聚合 ----------

_CHILD_METRICS = r"""
import os, sys
os.environ["PROMETHEUS_MULTIPROC_DIR"] = sys.argv[1]
from prometheus_client import Counter
c = Counter("gyl_test_mp_total", "multiproc test", ["status"])
c.labels("ok").inc(int(sys.argv[2]))
"""


def test_metrics_aggregates_multiple_worker_processes(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """多进程模式下 /metrics 聚合各 worker 的计数，而非只看到单个进程。"""
    import shutil
    import subprocess
    import sys
    import tempfile

    from gylapi.health import _metrics_registry
    from prometheus_client import generate_latest

    mp_dir = Path(tempfile.mkdtemp(prefix="gyl_metric_mp_"))
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(mp_dir))

    # 两个独立进程各写 3 和 5；环境变量须在 import prometheus_client 前设好。
    for n in (3, 5):
        subprocess.run(
            [sys.executable, "-c", _CHILD_METRICS, str(mp_dir), str(n)],
            check=True,
        )

    registry = _metrics_registry()
    assert registry is not None, "设置了多进程目录应返回聚合 registry"
    text = generate_latest(registry).decode()
    line = next(x for x in text.splitlines() if x.startswith("gyl_test_mp_total{"))
    assert line.endswith("8.0"), f"应聚合为 3+5=8，实际: {line}"
    shutil.rmtree(mp_dir, ignore_errors=True)


def test_metrics_single_process_when_no_multiproc_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    """未设置多进程目录（本地/pytest）时回退默认 registry，不受影响。"""
    import shutil
    import tempfile

    from gylapi.health import _metrics_registry

    monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
    assert _metrics_registry() is None

    # 目录存在但环境变量未设，仍走单进程
    d = Path(tempfile.mkdtemp(prefix="gyl_metric_sp_"))
    assert _metrics_registry() is None
    shutil.rmtree(d, ignore_errors=True)


# ---------- 自包含 HTML 看板 ----------

def test_dashboard_served_from_same_origin() -> None:
    """看板由同源路由提供，自动发现指标（不硬编码指标名），且不依赖外网 CDN。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from gylapi.health import router

    app = FastAPI()
    app.include_router(router)
    resp = TestClient(app).get("/dashboard")

    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    body = resp.text
    # 通用发现逻辑：解析 TYPE/HELP、按前缀分模块、动态生成图表
    for token in (
        "discoverMetrics",
        "parsePrometheus",
        "moduleOf",
        "bucketPercentile",
        "drawCounterChart",
        "drawHistogramChart",
        "drawGaugeChart",
        "fetchMetadata",
        "autoChineseName",
    ):
        assert token in body, f"看板缺少 {token}"
    # 单模块过滤要同时作用于卡片、图表和原始快照
    assert "只看模块" in body
    assert "renderRaw(parsed, selected)" in body
    # 不能硬编码任何业务指标名——新模块注册指标后应自动出现
    assert "gyl_scs_refresh_total" not in body
    assert "gylapi_http_requests_total" not in body
    # 医院内网通常无外网，不能依赖 CDN
    assert "cdn." not in body.lower()
    assert "https://" not in body


def test_dashboard_uses_relative_metrics_path() -> None:
    """数据源默认相对路径，挂在网关前缀下也能自动指向同源 /metrics。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from gylapi.health import router

    app = FastAPI()
    app.include_router(router)
    body = TestClient(app).get("/dashboard").text
    assert 'id="url" value="metrics"' in body
    assert "return 'metrics-metadata';" in body


def test_business_failure_metric_counts_code_50000(monkeypatch: pytest.MonkeyPatch) -> None:
    """旧契约 code=50000（HTTP 200）必须计入业务失败指标，便于告警。"""
    from gylapi import middleware

    calls: list[tuple[str, str]] = []

    class _FakeCounter:
        def labels(self, method: str, route: str) -> Any:
            calls.append((method, route))
            return type("_Child", (), {"inc": lambda self: None})()

    monkeypatch.setattr(middleware, "BUSINESS_FAILURE_TOTAL", _FakeCounter())
    monkeypatch.setattr(middleware, "_METRICS_ENABLED", True)

    middleware._record_business_failure(
        "POST", "/scs/sign", b'{"code":50000,"res":"unknown command"}'
    )
    assert calls == [("POST", "/scs/sign")]


def test_business_failure_metric_ignores_success_and_non_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成功响应、非 JSON、空 body 都不计入业务失败。"""
    from gylapi import middleware

    calls: list[tuple[str, str]] = []

    class _FakeCounter:
        def labels(self, method: str, route: str) -> Any:
            calls.append((method, route))
            return type("_Child", (), {"inc": lambda self: None})()

    monkeypatch.setattr(middleware, "BUSINESS_FAILURE_TOTAL", _FakeCounter())
    monkeypatch.setattr(middleware, "_METRICS_ENABLED", True)

    middleware._record_business_failure("POST", "/scs/sign", b'{"code":20000,"data":{}}')
    middleware._record_business_failure("GET", "/health/liveness", b"plain text")
    middleware._record_business_failure("POST", "/scs/sign", b"")
    assert calls == []


def test_gunicorn_startup_logs_env_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """env 只在 gunicorn 启动日志打印一次，且按 active 文件读取。"""
    import importlib.util
    import tempfile

    conf_path = Path(__file__).resolve().parents[1] / "gunicorn_conf.py"
    spec = importlib.util.spec_from_file_location("gyl_gunicorn_conf_test", conf_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    tmp_dir = Path(tempfile.mkdtemp(prefix="gyl_gunicorn_"))
    monkeypatch.setenv("GYL_CONFIG_DIR", str(tmp_dir))
    monkeypatch.delenv("GYL_ENV", raising=False)
    (tmp_dir / "gyl.env.active").write_text("GYL_ENV=prod\n", encoding="utf-8")
    spec.loader.exec_module(module)

    assert module._selected_env() == "prod"
    # gunicorn 自身日志走 stderr，由 start_gylapi.sh 的 2>&1 收进 gylapi-stdout.log；
    # 不再单独写 gunicorn.log（logrotate 中对应条目已移除）。
    assert module.errorlog == "-"
    assert module.accesslog is None
    messages: list[str] = []

    class _FakeLog:
        def info(self, fmt: str, *args: object) -> None:
            messages.append(fmt % args if args else fmt)

    class _FakeServer:
        log = _FakeLog()

    module.on_starting(_FakeServer())
    assert len(messages) == 1
    assert "env=prod" in messages[0]

    # 外部 GYL_ENV 覆盖 active 文件
    monkeypatch.setenv("GYL_ENV", "local")
    assert module._selected_env() == "local"


def test_metrics_metadata_served_from_same_origin() -> None:
    """中文元数据由同源接口提供，看板无需硬编码指标含义。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from gylapi.core.metrics import get_counter
    from gylapi.health import router

    get_counter(
        "gyl_test_metadata_total",
        "测试指标",
        display_name="测试总数",
        description="仅用于验证中文元数据接口",
        unit="次",
        module="test",
    )

    app = FastAPI()
    app.include_router(router)
    resp = TestClient(app).get("/metrics-metadata")

    assert resp.status_code == 200
    data = resp.json()
    assert data["gyl_test_metadata_total"] == {
        "display_name": "测试总数",
        "description": "仅用于验证中文元数据接口",
        "unit": "次",
        "module": "test",
    }


def test_rehab_handle_preserves_real_error_reason(caplog: pytest.LogCaptureFixture) -> None:
    """康复统一异常出口：业务/签名/DB/未预期失败的响应与日志都保留真实原因。"""
    import logging

    from gylapi.api.rehab.common import _handle
    from gylapi.api.rehab.record.store import ClinicalError
    from gylapi.common.global_tools import SignError
    from gylapi.core.db import DatabaseError

    cases = [
        ClinicalError("缺少签名人身份"),
        SignError("签名上传失败: 404"),
        DatabaseError("not all arguments converted during string formatting"),
        RuntimeError("unexpected boom"),
        OSError("bad zip"),
    ]
    import json

    from gylapi.core.db import DatabaseError

    # 业务/签名/IO 类异常：响应与日志都保留真实原因；
    # 数据库与未预期异常：日志保留真实原因，响应脱敏为可读文案 + request_id。
    # OSError 属于 docx 损坏的业务提示，仍原样透出；只有 DatabaseError/RuntimeError 脱敏
    business_cases = [exc for exc in cases if not isinstance(exc, (DatabaseError, RuntimeError))]
    with caplog.at_level(logging.WARNING, logger="gylapi.rehab.common"):
        for exc in business_cases:
            body = json.loads(_handle(exc).body)
            assert body["code"] == 50000
            assert str(exc) in body["res"], f"响应文案丢失真实原因: {exc}"
    for exc in business_cases:
        assert any(str(exc) in r.getMessage() for r in caplog.records), (
            f"日志丢失真实原因: {exc}"
        )
    caplog.clear()  # 仅清业务轮日志，下面重跑系统异常轮
    with caplog.at_level(logging.WARNING, logger="gylapi.rehab.common"):
        for exc in cases:
            if type(exc) in (DatabaseError, RuntimeError):
                body = json.loads(_handle(exc).body)
                assert body["code"] == 50000
                assert "请求号" in body["res"]
                assert str(exc) not in body["res"], f"系统异常不应把内部细节返给前端: {exc}"
    for exc in cases:
        if type(exc) in (DatabaseError, RuntimeError):
            assert any(str(exc) in r.getMessage() for r in caplog.records), (
                f"日志丢失真实原因: {exc}"
            )
