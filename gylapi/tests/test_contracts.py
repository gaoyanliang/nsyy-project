"""阶段 0 路由快照与异常响应契约测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from gylapi.core.exception import install_exception_handlers
from gylapi.main import create_app
from gylapi.middleware import RequestContextMiddleware

SNAPSHOT_PATH = Path(__file__).with_name("routes_snapshot.json")


def iter_public_routes(app: FastAPI) -> list[tuple[str, list[str]]]:
    """展开路由；兼容新版 FastAPI 的 _IncludedRouter 懒加载表示。"""

    def walk(routes: list[Any]) -> list[tuple[str, list[str]]]:
        result: list[tuple[str, list[str]]] = []
        for route in routes:
            nested = getattr(route, "original_router", None)
            if nested is not None:
                result.extend(walk(list(nested.routes)))
                continue
            methods = sorted(getattr(route, "methods", None) or [])
            result.append((getattr(route, "path", ""), methods))
        return result

    return sorted(walk(list(app.routes)))


def test_route_snapshot() -> None:
    actual = iter_public_routes(create_app())
    expected = [tuple(item) for item in json.loads(SNAPSHOT_PATH.read_text())]

    if os.getenv("GYL_UPDATE_SNAPSHOTS") == "1":
        SNAPSHOT_PATH.write_text(
            json.dumps(actual, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        return

    assert actual == expected, (
        "路由发生变化，请确认是否有意变更；"
        "如确认，设置 GYL_UPDATE_SNAPSHOTS=1 重新运行以更新快照"
    )


def _probe_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)

    @app.get("/probe/validate")
    async def validate(value: int) -> dict[str, int]:
        return {"value": value}

    @app.get("/probe/boom")
    async def boom() -> None:
        raise RuntimeError("password=secret123")

    install_exception_handlers(app)
    return app


def test_404_error_contract() -> None:
    response = TestClient(create_app()).get("/not-exist")
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "not_found"
    assert body["error"]["request_id"]
    assert response.headers["x-request-id"] == body["error"]["request_id"]


def test_405_error_contract() -> None:
    response = TestClient(create_app()).post("/health/liveness")
    assert response.status_code == 405
    assert response.json()["error"]["code"] == "method_not_allowed"


def test_422_does_not_reflect_input() -> None:
    response = TestClient(_probe_app()).get("/probe/validate", params={"value": "abc"})
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    assert body["error"]["request_id"]
    assert body["error"]["details"][0]["field"] == "query.value"
    # 只检查字段明细，不对整个 body 断言：随机 request_id 可能偶然含相同子串。
    assert "abc" not in json.dumps(body["error"]["details"], ensure_ascii=False)


def test_500_hides_exception_text() -> None:
    response = TestClient(_probe_app()).get("/probe/boom")
    assert response.status_code == 500
    body = response.json()
    assert body["error"]["code"] == "internal_server_error"
    assert body["error"]["message"] == "服务内部错误"
    assert body["error"]["request_id"]
    assert "secret123" not in response.text
    assert "RuntimeError" not in response.text
    assert response.headers["x-request-id"]


# ---------------------------------------------------------------------------
# 旧契约序列化：对齐 Flask jsonify（datetime -> RFC 822，Decimal/UUID -> str）
# ---------------------------------------------------------------------------

def test_legacy_ok_serializes_datetime_like_flask() -> None:
    """DB 行里的 datetime/date 必须像老 jsonify 一样输出 RFC 822，避免 500 或契约漂移。"""
    from datetime import date, datetime
    from decimal import Decimal
    import uuid

    from gylapi.api.legacy import ok

    fixed_uuid = uuid.UUID("12345678-1234-5678-1234-567812345678")
    resp = ok({
        "dt": datetime(2026, 12, 3, 8, 0, 0),
        "day": date(2026, 12, 3),
        "amount": Decimal("12.50"),
        "uid": fixed_uuid,
        "plain": "正常",
    })
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["code"] == 20000
    assert body["data"]["dt"] == "Thu, 03 Dec 2026 08:00:00 GMT"
    assert body["data"]["day"] == "Thu, 03 Dec 2026 00:00:00 GMT"
    assert body["data"]["amount"] == "12.50"
    assert body["data"]["uid"] == "12345678-1234-5678-1234-567812345678"
    assert body["data"]["plain"] == "正常"


def test_respond_catches_serialization_error_as_legacy_fail() -> None:
    """序列化失败应回 code=50000（对齐老 api_response 的 jsonify 在 try 内），不是 500 traceback。"""
    from gylapi.api.legacy import CODE_FAIL, respond

    class _Bad:
        pass

    resp = respond(lambda: {"bad": _Bad()}, sanitizer=lambda exc: f"bad: {type(exc).__name__}")
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["code"] == CODE_FAIL
    assert "bad: TypeError" in body["res"]
    assert "data" not in body  # compact schema


def test_legacy_ok_serializes_nested_datetime_like_flask() -> None:
    """多层 dict / list 嵌套里的 datetime 也必须递归序列化，防止换回默认 JSONResponse 时回归。"""
    from datetime import datetime, timezone

    from gylapi.api.legacy import ok

    nested = {
        "top": datetime(2026, 12, 3, 11, 0, 0),
        "level1": {
            "dt": datetime(2026, 12, 3, 8, 0, 0),
            "level2": {
                "list": [
                    {"dt2": datetime(2026, 12, 3, 9, 30, 0)},
                    {"dt3": datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)},
                ],
                "deep": {"dt4": datetime(2026, 12, 3, 12, 0, 0, 123456)},
            },
        },
    }
    resp = ok(nested, schema="compact")
    assert resp.status_code == 200
    data = json.loads(resp.body)["data"]
    assert data["top"] == "Thu, 03 Dec 2026 11:00:00 GMT"
    assert data["level1"]["dt"] == "Thu, 03 Dec 2026 08:00:00 GMT"
    assert data["level1"]["level2"]["list"][0]["dt2"] == "Thu, 03 Dec 2026 09:30:00 GMT"
    assert data["level1"]["level2"]["list"][1]["dt3"] == "Thu, 03 Dec 2026 10:00:00 GMT"
    # 微秒按老系统行为丢弃
    assert data["level1"]["level2"]["deep"]["dt4"] == "Thu, 03 Dec 2026 12:00:00 GMT"


def test_legacy_ok_format_datetime_false_uses_str() -> None:
    """format_datetime=False 时时间字段用 str() 原样输出，默认仍是 RFC 822。"""
    from datetime import date, datetime, timezone
    from decimal import Decimal

    from gylapi.api.legacy import ok

    data = {
        "dt": datetime(2026, 12, 3, 8, 0, 0),
        "dt_us": datetime(2026, 12, 3, 8, 0, 0, 123456),
        "aware": datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc),
        "day": date(2026, 12, 3),
        "amount": Decimal("12.50"),
        "nested": {"inner": datetime(2026, 12, 3, 9, 30, 0)},
    }

    # 默认：RFC 822（回归保护）
    default_body = json.loads(ok(data, schema="compact").body)["data"]
    assert default_body["dt"] == "Thu, 03 Dec 2026 08:00:00 GMT"
    assert default_body["nested"]["inner"] == "Thu, 03 Dec 2026 09:30:00 GMT"

    # False：Python str() 原生格式（微秒保留、时区保留）
    raw_body = json.loads(ok(data, schema="compact", format_datetime=False).body)["data"]
    assert raw_body["dt"] == "2026-12-03 08:00:00"
    assert raw_body["dt_us"] == "2026-12-03 08:00:00.123456"
    assert raw_body["aware"] == "2026-12-03 10:00:00+00:00"
    assert raw_body["day"] == "2026-12-03"
    assert raw_body["nested"]["inner"] == "2026-12-03 09:30:00"
    # Decimal 等非时间类型不受开关影响
    assert raw_body["amount"] == "12.50"


def test_respond_and_domain_wrappers_pass_format_datetime() -> None:
    """respond / SCS _respond / DR dr_ok 都要把 format_datetime 透传到序列化层。"""
    from datetime import datetime

    from gylapi.api.discharge_risk.response import dr_ok
    from gylapi.api.legacy import respond
    from gylapi.api.shift_change.router import _respond

    dt = datetime(2026, 12, 3, 8, 0, 0)

    assert json.loads(respond(lambda: {"dt": dt}, format_datetime=False).body)["data"]["dt"] == "2026-12-03 08:00:00"
    assert json.loads(_respond(lambda: {"dt": dt}, format_datetime=False).body)["data"]["dt"] == "2026-12-03 08:00:00"
    assert json.loads(dr_ok({"dt": dt}, format_datetime=False).body)["data"]["dt"] == "2026-12-03 08:00:00"

    # 三条链路默认行为不变
    for resp in (respond(lambda: {"dt": dt}), _respond(lambda: {"dt": dt}), dr_ok({"dt": dt})):
        assert json.loads(resp.body)["data"]["dt"] == "Thu, 03 Dec 2026 08:00:00 GMT"
