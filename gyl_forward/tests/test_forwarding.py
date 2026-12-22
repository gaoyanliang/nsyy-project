"""gyl_forward 转发层测试。

覆盖：白名单精确性（含未迁 6 条不转发）、开关、透传、request_id、
安全回退（连接失败 / 404）、不回退（读超时 / 5xx）、SSRF 防绕、
路由决策日志（DEBUG 默认 / GYL_FORWARD_TRACE 提升到 INFO）。
"""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path
from typing import Any

import pytest
import requests
from flask import Flask, request
from werkzeug.datastructures import Headers

from gyl_forward import config, proxy
from gyl_forward.rules import (
    APP_VERSION,
    DISCHARGE_RISK,
    SHIFT_CHANGE,
    HOSPITAL_CLASS,
    PRE_HOSPITAL_SYSTEM,
    SIGNING,
    REHAB,
    SHIFT_CHANGE_NOT_MIGRATED,
    count_by_domain,
    match_rule,
    to_upstream_path,
)


class FakeRaw:
    """提供 raw.headers.getlist，验证 Set-Cookie 多值保留。"""

    def __init__(self, headers: list[tuple[str, str]]):
        self.headers = Headers(headers)


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        content: bytes = b'{"code":20000}',
        headers: list[tuple[str, str]] | None = None,
    ):
        self.status_code = status_code
        self.content = content
        raw_headers = headers if headers is not None else [("Content-Type", "application/json")]
        self.headers = Headers(raw_headers)
        self.raw = FakeRaw(raw_headers)


@pytest.fixture(autouse=True)
def reset_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "GYL_FORWARD_ENABLED",
        "GYL_FORWARD_APP_VERSION",
        "GYL_FORWARD_DISCHARGE_RISK",
        "GYL_FORWARD_SHIFT_CHANGE",
        "GYL_FORWARD_HOSPITAL_CLASS",
        "GYL_FORWARD_PRE_HOSPITAL_SYSTEM",
        "GYL_FORWARD_SIGNING",
        "GYL_FORWARD_REHAB",
        "GYL_FORWARD_TARGET",
        "GYL_FORWARD_CONNECT_TIMEOUT",
        "GYL_FORWARD_READ_TIMEOUT",
        "GYL_FORWARD_FALLBACK_ON_CONNECT_ERROR",
        "GYL_FORWARD_FALLBACK_ON_404",
        "GYL_FORWARD_TRACE",
    ):
        monkeypatch.delenv(key, raising=False)
    # 隔离磁盘上可能存在的真实 config/gyl.env.<env>，保证用例不受本地配置影响。
    monkeypatch.setenv("GYL_FORWARD_CONFIG_FILE", str(Path(__file__).with_name("no-such.env")))
    monkeypatch.setattr(proxy, "SESSION", _CapturingSession())


class _CapturingSession:
    """替换 proxy.SESSION，记录调用并可编程返回/抛错。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.response: FakeResponse | None = None
        self.exc: Exception | None = None

    def mount(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        pass

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa: ANN401
        # 与真实 requests 一致：headers 必须是 mapping，否则立即报错。
        assert hasattr(kwargs.get("headers"), "items"), "headers must be a mapping"
        self.calls.append({"method": method, "url": url, **kwargs})
        if self.exc is not None:
            raise self.exc
        return self.response or FakeResponse()


def enable(monkeypatch: pytest.MonkeyPatch, *domains: str) -> None:
    monkeypatch.setenv("GYL_FORWARD_ENABLED", "true")
    for domain in domains:
        monkeypatch.setenv(f"GYL_FORWARD_{domain}", "true")


def legacy_app() -> Flask:
    app = Flask(__name__)

    @app.route("/gyl/scs/vip_list", methods=["POST"])
    def legacy_vip() -> Any:
        return {"source": "legacy", "body": request.get_data(as_text=True)}

    @app.route("/gyl/dr/patients", methods=["GET"])
    def legacy_patients() -> Any:
        return {"source": "legacy"}

    @app.route("/gyl/scs/legacy_only", methods=["POST", "GET"])
    def legacy_dept() -> Any:
        return {"source": "legacy"}

    proxy.install_forwarding(app)
    return app


# ---------------- 白名单精确性 ----------------


def test_whitelist_counts_and_domains() -> None:
    assert count_by_domain() == {
        APP_VERSION: 2,
        DISCHARGE_RISK: 8,
        SHIFT_CHANGE: 30,
        HOSPITAL_CLASS: 1,
        PRE_HOSPITAL_SYSTEM: 15,
        SIGNING: 7,
        REHAB: 3,
    }


def test_all_migrated_paths_match() -> None:
    migrated = [
        ("GET", "/gyl/app_version/query_app_version/ios/1.0", APP_VERSION),
        ("POST", "/gyl/app_version/query_app_version/ios/1.0", APP_VERSION),
        ("POST", "/gyl/dr/patients/import", DISCHARGE_RISK),
        ("POST", "/gyl/dr/patients/import-file", DISCHARGE_RISK),
        ("POST", "/gyl/dr/patients/score", DISCHARGE_RISK),
        ("GET", "/gyl/dr/patients", DISCHARGE_RISK),
        ("POST", "/gyl/dr/patients/12/rescore", DISCHARGE_RISK),
        ("PUT", "/gyl/dr/patients/12", DISCHARGE_RISK),
        ("GET", "/gyl/dr/patients/12", DISCHARGE_RISK),
        ("GET", "/gyl/dr/statistics/daily", DISCHARGE_RISK),
        ("POST", "/gyl/scs/delete_shift_data", SHIFT_CHANGE),
        ("GET", "/gyl/scs/shift_data", SHIFT_CHANGE),
        ("POST", "/gyl/scs/shift_data_by_key", SHIFT_CHANGE),
        ("GET", "/gyl/scs/new_shift_data", SHIFT_CHANGE),
        ("POST", "/gyl/scs/update_patient_count", SHIFT_CHANGE),
        ("GET", "/gyl/scs/new_shift_bed_data", SHIFT_CHANGE),
        ("POST", "/gyl/scs/query_shift_config", SHIFT_CHANGE),
        ("GET", "/gyl/scs/shift_config", SHIFT_CHANGE),
        ("POST", "/gyl/scs/shift_info", SHIFT_CHANGE),
        ("GET", "/gyl/scs/fourth_surgery", SHIFT_CHANGE),
        ("POST", "/gyl/scs/shift_change_report", SHIFT_CHANGE),
        ("GET", "/gyl/scs/shift_change_report", SHIFT_CHANGE),
        ("POST", "/gyl/scs/query_patient_info", SHIFT_CHANGE),
        ("POST", "/gyl/scs/fetch_doctor_title", SHIFT_CHANGE),
        ("GET", "/gyl/scs/fetch_doctor_title", SHIFT_CHANGE),
        ("POST", "/gyl/scs/dept_list", SHIFT_CHANGE),
        ("GET", "/gyl/scs/dept_list", SHIFT_CHANGE),
        ("POST", "/gyl/scs/vip_list", SHIFT_CHANGE),
        ("POST", "/gyl/scs/sign", SHIFT_CHANGE),
        ("POST", "/gyl/scs/refresh_shift_data", SHIFT_CHANGE),
        ("POST", "/gyl/hosp_class/v1", HOSPITAL_CLASS),
        ("POST", "/gyl/phs/register", PRE_HOSPITAL_SYSTEM),
        ("POST", "/gyl/phs/delete_register", PRE_HOSPITAL_SYSTEM),
        ("POST", "/gyl/phs/update_patient_info", PRE_HOSPITAL_SYSTEM),
        ("POST", "/gyl/phs/query_patient_info", PRE_HOSPITAL_SYSTEM),
        ("GET", "/gyl/phs/query_patient_info", PRE_HOSPITAL_SYSTEM),
        ("POST", "/gyl/phs/query_patient_list", PRE_HOSPITAL_SYSTEM),
        ("GET", "/gyl/phs/query_patient_list", PRE_HOSPITAL_SYSTEM),
        ("POST", "/gyl/phs/query_record_list", PRE_HOSPITAL_SYSTEM),
        ("GET", "/gyl/phs/query_record_list", PRE_HOSPITAL_SYSTEM),
        ("POST", "/gyl/phs/query_patient_record_list", PRE_HOSPITAL_SYSTEM),
        ("GET", "/gyl/phs/query_patient_record_list", PRE_HOSPITAL_SYSTEM),
        ("POST", "/gyl/phs/create_patient_record", PRE_HOSPITAL_SYSTEM),
        ("GET", "/gyl/phs/create_patient_record", PRE_HOSPITAL_SYSTEM),
        ("POST", "/gyl/phs/car_no_list", PRE_HOSPITAL_SYSTEM),
        ("GET", "/gyl/phs/car_no_list", PRE_HOSPITAL_SYSTEM),
        ("POST", "/gyl/signer/opera_sign", SIGNING),
        ("POST", "/gyl/yun_signer/opera_sign", SIGNING),
        ("POST", "/gyl/hand_signer/opera_sign", SIGNING),
        ("POST", "/gyl/signer/store_pdf", SIGNING),
        ("POST", "/gyl/receive", SIGNING),
        ("POST", "/gyl/receiver", SIGNING),
        ("POST", "/gyl/receiver/yunsign/verifySignData", SIGNING),
    ]
    for method, path, domain in migrated:
        rule = match_rule(method, path)
        assert rule is not None, (method, path)
        assert rule.domain == domain


def test_all_scs_paths_migrated() -> None:
    """交接班域 17 条路由已全部迁移，未迁集合为空。"""
    assert SHIFT_CHANGE_NOT_MIGRATED == ()
    for path in (
        "/gyl/scs/refresh_shift_data",
        "/gyl/scs/sign",
        "/gyl/scs/vip_list",
    ):
        assert match_rule("POST", path) is not None


def test_rehab_paths_match() -> None:
    """康复为全新服务：/gyl/rehab/... 接口与 /gyl/rehab-* 静态页全部转发。"""
    rehab_paths = [
        ("GET", "/gyl/rehab/staff"),
        ("GET", "/gyl/rehab/schedule/week"),
        ("GET", "/gyl/rehab/clinical/workbench"),
        ("GET", "/gyl/rehab/clinical/orders"),
        ("GET", "/gyl/rehab/clinical/comparison/overview"),
        ("GET", "/gyl/rehab/forms/bootstrap"),
        ("GET", "/gyl/rehab/forms/patients"),
        ("POST", "/gyl/rehab/staff/import"),
        ("POST", "/gyl/rehab/schedule/cell"),
        ("POST", "/gyl/rehab/clinical/order/void"),
        ("POST", "/gyl/rehab/forms/record/save"),
        ("POST", "/gyl/rehab/forms/import"),
        # 后端托管静态页与脚本（前端 rehabPageUrl 拼 /gyl 前缀）
        ("GET", "/gyl/rehab-board"),
        ("GET", "/gyl/rehab-patient-history"),
        ("GET", "/gyl/rehab-clinical-admin"),
        ("GET", "/gyl/rehab-clinical-workbench"),
        ("GET", "/gyl/rehab-comparison"),
        ("GET", "/gyl/rehab-form-view"),
        ("GET", "/gyl/rehab-pager.js"),
        ("GET", "/gyl/rehab-dialog.js"),
    ]
    for method, path in rehab_paths:
        rule = match_rule(method, path)
        assert rule is not None, (method, path)
        assert rule.domain == REHAB, path
    # 跨域预检：本地 6060 → 8080 的 POST(JSON) 会先发 OPTIONS，须同样命中康复域
    assert match_rule("OPTIONS", "/gyl/rehab/forms/record/save").domain == REHAB


def test_rehab_upstream_path_strips_gyl() -> None:
    """剥掉 /gyl 后须命中 gylapi 真实路由（/rehab/... 或 /rehab-*）。"""
    assert to_upstream_path("/gyl/rehab/staff") == "/rehab/staff"
    assert to_upstream_path("/gyl/rehab/clinical/orders") == "/rehab/clinical/orders"
    assert to_upstream_path("/gyl/rehab-comparison") == "/rehab-comparison"


def test_rehab_wrong_shape_never_forward() -> None:
    """通配仅认 rehab 后紧跟 / 或 -，不误吞相似路径。"""
    assert match_rule("GET", "/gyl/rehabilitation") is None
    assert match_rule("GET", "/gyl/rehab") is None
    assert match_rule("DELETE", "/gyl/rehab/staff") is None


def test_rehab_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """总开关/域开关未开时，康复请求不转发。"""
    app = Flask(__name__)

    @app.route("/gyl/rehab/staff")
    def legacy_rehab_staff() -> Any:
        return {"source": "legacy"}

    proxy.install_forwarding(app)
    client = app.test_client()
    # 默认全关
    assert client.get("/gyl/rehab/staff").get_json()["source"] == "legacy"
    assert proxy.SESSION.calls == []
    # 只开总开关，域开关仍关
    enable(monkeypatch)
    assert client.get("/gyl/rehab/staff").get_json()["source"] == "legacy"
    assert proxy.SESSION.calls == []


def test_rehab_forwarded_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """两开关都开时，康复请求转发到新服务并剥掉 /gyl。"""
    proxy.SESSION.response = FakeResponse(content=b'{"code":20000,"data":[]}')
    enable(monkeypatch, "REHAB")
    app = Flask(__name__)
    proxy.install_forwarding(app)
    response = app.test_client().get("/gyl/rehab/staff")
    assert response.get_json() == {"code": 20000, "data": []}
    assert len(proxy.SESSION.calls) == 1
    assert proxy.SESSION.calls[0]["url"] == "http://127.0.0.1:8083/rehab/staff"


def test_unrelated_and_sensitive_paths_never_forward() -> None:
    for path in (
        "/gyl/critical_value/execute_sql",
        "/gyl/scs/vip_list/../dept_list",
        "/scs/vip_list",
        "/gyl/dr/patients/abc",
    ):
        assert match_rule("POST", path) is None


def test_wrong_method_never_forward() -> None:
    assert match_rule("DELETE", "/gyl/scs/vip_list") is None
    assert match_rule("POST", "/gyl/dr/patients") is None


def test_to_upstream_path() -> None:
    assert to_upstream_path("/gyl/scs/vip_list") == "/scs/vip_list"
    assert to_upstream_path("/scs/vip_list") == "/scs/vip_list"


# ---------------- 开关 ----------------


def test_disabled_by_default_goes_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    response = legacy_app().test_client().post("/gyl/scs/vip_list")
    assert response.get_json()["source"] == "legacy"
    assert proxy.SESSION.calls == []


def test_master_on_but_domain_off_goes_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch)  # 只开总开关
    response = legacy_app().test_client().post("/gyl/scs/vip_list")
    assert response.get_json()["source"] == "legacy"
    assert proxy.SESSION.calls == []


def test_other_domain_on_does_not_forward_this_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch, APP_VERSION)
    response = legacy_app().test_client().post("/gyl/scs/vip_list")
    assert response.get_json()["source"] == "legacy"


# ---------------- 命中转发与透传 ----------------


def test_hit_forwards_and_short_circuits_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    proxy.SESSION.response = FakeResponse(
        200, b'{"code":20000,"data":{"ok":true}}', [("Content-Type", "application/json")]
    )
    response = legacy_app().test_client().post("/gyl/scs/vip_list", json={"a": 1})
    assert response.status_code == 200
    assert response.get_json() == {"code": 20000, "data": {"ok": True}}
    assert len(proxy.SESSION.calls) == 1


def test_query_and_body_and_headers_passthrough(monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    client = legacy_app().test_client()
    client.set_cookie("session", "abc", domain="localhost")
    # 同一 client 的 cookie 按 Host 匹配；Host 伪装在 test_target_only_from_config 单独测。
    client.post(
        "/gyl/scs/vip_list?dept=722&x=1",
        data=json.dumps({"k": "v"}),
        content_type="application/json",
        headers={
            "Authorization": "Bearer t",
            "X-Forwarded-For": "1.2.3.4",
            "X-Request-Id": "trace-123",
        },
    )
    call = proxy.SESSION.calls[0]
    assert call["method"] == "POST"
    assert call["url"].endswith("/scs/vip_list?dept=722&x=1")
    assert call["data"] == b'{"k": "v"}'
    headers = {k.lower(): v for k, v in call["headers"].items()}
    assert headers["content-type"] == "application/json"
    assert headers["cookie"] == "session=abc"
    assert headers["authorization"] == "Bearer t"
    assert headers["x-request-id"] == "trace-123"
    assert "host" not in headers
    assert "x-forwarded-for" not in headers


def test_multipart_body_passthrough(monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch, DISCHARGE_RISK)
    client = legacy_app().test_client()
    # import-file 未在 legacy_app 注册老视图，但命中转发即可
    from flask import Blueprint

    # 直接构造请求上下文验证 body 透传
    app = Flask(__name__)
    proxy.install_forwarding(app)
    with app.test_client() as c:
        c.post(
            "/gyl/dr/patients/import-file",
            data={"file": (io.BytesIO(b"a,b\n1,2\n"), "p.csv")},
            content_type="multipart/form-data",
        )
    call = proxy.SESSION.calls[0]
    assert call["url"].endswith("/dr/patients/import-file")
    assert b"p.csv" in call["data"]
    assert any(k.lower() == "content-type" and "multipart" in v for k, v in call["headers"].items())


def test_x_request_id_generated_when_missing_or_invalid(monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    client = legacy_app().test_client()
    client.post("/gyl/scs/vip_list", headers={"X-Request-Id": "bad id!"})
    rid = dict(proxy.SESSION.calls[0]["headers"])["X-Request-Id"]
    assert len(rid) == 32
    assert response_id_ok(rid)


def response_id_ok(value: str) -> bool:
    return bool(proxy._SAFE_REQUEST_ID.fullmatch(value))


def test_response_headers_filtered_and_request_id_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    proxy.SESSION.response = FakeResponse(
        200,
        b"{}",
        [
            ("Content-Type", "application/json"),
            ("Connection", "keep-alive"),
            ("Content-Encoding", "gzip"),
            ("Content-Length", "999"),
            ("Set-Cookie", "a=1"),
            ("Set-Cookie", "b=2"),
            ("X-Request-Id", "upstream-id"),
        ],
    )
    response = legacy_app().test_client().post("/gyl/scs/vip_list")
    # 端到端同一 request_id：上游头被本层生成的 id 覆盖，便于日志串联。
    assert response.headers["X-Request-Id"] != "upstream-id"
    assert response_id_ok(response.headers["X-Request-Id"])
    assert "Connection" not in response.headers
    assert "Content-Encoding" not in response.headers
    cookies = response.headers.getlist("Set-Cookie")
    assert "a=1" in cookies and "b=2" in cookies


# ---------------- 降级策略 ----------------


def test_connect_error_falls_back_and_body_still_readable(monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    proxy.SESSION.exc = requests.exceptions.ConnectionError("refused")
    response = legacy_app().test_client().post(
        "/gyl/scs/vip_list", data="hello", content_type="text/plain"
    )
    body = response.get_json()
    assert body["source"] == "legacy"
    assert body["body"] == "hello"  # 回退后老视图仍能读到 body


def test_404_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    proxy.SESSION.response = FakeResponse(404, b"not found")
    response = legacy_app().test_client().post("/gyl/scs/vip_list")
    assert response.get_json()["source"] == "legacy"


def test_read_timeout_does_not_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    proxy.SESSION.exc = requests.exceptions.ReadTimeout("slow")
    response = legacy_app().test_client().post("/gyl/scs/vip_list")
    assert response.status_code == 504
    assert response.get_json()["code"] == 50000
    assert response.headers["X-Request-Id"]


def test_5xx_passes_through_no_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    proxy.SESSION.response = FakeResponse(503, b'{"error":"busy"}')
    response = legacy_app().test_client().post("/gyl/scs/vip_list")
    assert response.status_code == 503
    assert response.data == b'{"error":"busy"}'


def test_connect_error_no_fallback_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    monkeypatch.setenv("GYL_FORWARD_FALLBACK_ON_CONNECT_ERROR", "false")
    proxy.SESSION.exc = requests.exceptions.ConnectionError("refused")
    response = legacy_app().test_client().post("/gyl/scs/vip_list")
    assert response.status_code == 502


def test_404_no_fallback_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    monkeypatch.setenv("GYL_FORWARD_FALLBACK_ON_404", "false")
    proxy.SESSION.response = FakeResponse(404, b"nf")
    response = legacy_app().test_client().post("/gyl/scs/vip_list")
    assert response.status_code == 404


# ---------------- SSRF / 配置 ----------------


def test_target_only_from_config(monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    monkeypatch.setenv("GYL_FORWARD_TARGET", "http://127.0.0.1:8083")
    client = legacy_app().test_client()
    client.post(
        "/gyl/scs/vip_list",
        headers={"Host": "attacker.example", "X-Forwarded-Host": "attacker.example"},
    )
    assert proxy.SESSION.calls[0]["url"].startswith("http://127.0.0.1:8083/scs/vip_list")


@pytest.mark.parametrize("bad", ["ftp://x", "http://u:p@x", "http://x?q=1", "not-a-url"])
def test_invalid_target_returns_502_without_call(monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    monkeypatch.setenv("GYL_FORWARD_TARGET", bad)
    response = legacy_app().test_client().post("/gyl/scs/vip_list")
    assert response.status_code == 502
    assert proxy.SESSION.calls == []


def test_install_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    app = Flask(__name__)
    proxy.install_forwarding(app)
    before_count = len(app.before_request_funcs.get(None, []))
    proxy.install_forwarding(app)
    assert len(app.before_request_funcs.get(None, [])) == before_count == 1


# ---------------- 路由决策日志 ----------------


def _trace_records(caplog: pytest.LogCaptureFixture) -> list[Any]:
    return [r for r in caplog.records if r.name == "gyl_forward" and "route_decision" in r.getMessage()]


def test_trace_not_in_whitelist_logs_legacy_endpoint(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    caplog.set_level("DEBUG", logger="gyl_forward")
    legacy_app().test_client().post("/gyl/scs/legacy_only")  # 白名单外路径，老视图存在
    records = _trace_records(caplog)
    assert len(records) == 1
    msg = records[0].getMessage()
    assert "event=legacy_not_in_whitelist" in msg
    assert "request_id=" in msg  # 白名单外请求也要能串联日志
    assert "path=/gyl/scs/legacy_only" in msg
    assert "legacy_dept" in msg  # 打印了实际 Flask 视图函数
    assert records[0].levelname == "DEBUG"


def test_trace_master_off_and_domain_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="gyl_forward")
    client = legacy_app().test_client()
    # 总开关关
    client.post("/gyl/scs/vip_list")
    # 总开关开、域开关关
    monkeypatch.setenv("GYL_FORWARD_ENABLED", "true")
    client.post("/gyl/scs/vip_list")
    messages = [r.getMessage() for r in _trace_records(caplog)]
    assert any("event=legacy_master_off" in m for m in messages)
    assert any("event=legacy_domain_off" in m for m in messages)
    assert all("domain=SHIFT_CHANGE" in m for m in messages)


def test_trace_successful_forward_logs_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """成功转发完全不打路由决策日志（即使 DEBUG 级别也不打）。"""
    enable(monkeypatch, SHIFT_CHANGE)
    caplog.set_level("DEBUG", logger="gyl_forward")
    legacy_app().test_client().post("/gyl/scs/vip_list")
    assert _trace_records(caplog) == []


def test_trace_fallback_logs_reason(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    caplog.set_level("DEBUG", logger="gyl_forward")
    proxy.SESSION.exc = requests.exceptions.ConnectionError("refused")
    legacy_app().test_client().post("/gyl/scs/vip_list")
    messages = [r.getMessage() for r in _trace_records(caplog)]
    assert any("event=fallback_to_legacy" in m and "reason=connect_error" in m for m in messages)


def test_successful_forward_logs_nothing_but_failure_still_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """成功转发不打 INFO 日志；仅异常/回退记录，避免正常流量淹没问题。"""
    enable(monkeypatch, SHIFT_CHANGE)
    caplog.set_level("INFO", logger="gyl_forward")
    proxy.SESSION.exc = None

    def _gyl_forward_logs() -> list[Any]:
        return [r for r in caplog.records if r.name == "gyl_forward"]

    legacy_app().test_client().post("/gyl/scs/vip_list")
    assert _gyl_forward_logs() == [], "成功转发不应打印任何 gyl_forward 日志"

    caplog.clear()
    proxy.SESSION.exc = requests.exceptions.ConnectionError("refused")
    legacy_app().test_client().post("/gyl/scs/vip_list")
    messages = [r.getMessage() for r in _gyl_forward_logs()]
    assert any("reason=connect_error" in m for m in messages)
    assert any(r.levelno >= logging.WARNING for r in _gyl_forward_logs())


def test_trace_env_promotes_to_info(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    monkeypatch.setenv("GYL_FORWARD_TRACE", "true")
    # 只捕获 INFO 及以上：模拟生产 INFO 级别
    caplog.set_level("INFO", logger="gyl_forward")
    # 用白名单外路径触发（成功转发已静默，不再产生决策日志）
    legacy_app().test_client().post("/gyl/scs/legacy_only")
    records = _trace_records(caplog)
    assert len(records) == 1
    assert records[0].levelname == "INFO"
    assert "event=legacy_not_in_whitelist" in records[0].getMessage()


def test_trace_skips_static_and_socketio(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    caplog.set_level("DEBUG", logger="gyl_forward")
    client = legacy_app().test_client()
    client.get("/static/x.css")
    client.get("/socket.io/?EIO=4&transport=polling")
    assert _trace_records(caplog) == []


def test_trace_does_not_log_secrets(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    enable(monkeypatch, SHIFT_CHANGE)
    caplog.set_level("DEBUG", logger="gyl_forward")
    client = legacy_app().test_client()
    client.set_cookie("session", "secret-cookie", domain="localhost")
    client.post("/gyl/scs/vip_list", headers={"Authorization": "Bearer secret-token"})
    joined = " ".join(r.getMessage() for r in _trace_records(caplog))
    assert "secret-cookie" not in joined
    assert "secret-token" not in joined
