"""阶段 0 应用层安全补偿控制测试。"""

from __future__ import annotations

import ipaddress

from fastapi import FastAPI
from fastapi.testclient import TestClient

from gylapi.core.exception import install_exception_handlers
from gylapi.middleware import RequestContextMiddleware
from gylapi.security import SecurityConfig, SecurityMiddleware


def _app(config: SecurityConfig) -> FastAPI:
    app = FastAPI()
    app.add_middleware(SecurityMiddleware, config=config)
    app.add_middleware(RequestContextMiddleware)

    @app.get("/health/liveness")
    async def liveness() -> dict[str, str]:
        return {"status": "alive"}

    @app.get("/gyl/critical_value/execute_sql")
    async def dangerous() -> dict[str, str]:
        return {"status": "should_not_reach"}

    install_exception_handlers(app)
    return app


def test_no_cidr_allows_all() -> None:
    client = TestClient(_app(SecurityConfig()), client=("192.168.1.9", 1234))
    assert client.get("/health/liveness").status_code == 200


def test_cidr_allow_and_deny() -> None:
    app = _app(SecurityConfig(allowed_cidrs=(ipaddress.ip_network("10.0.0.0/8"),)))
    allowed = TestClient(app, client=("10.1.2.3", 1234))
    denied = TestClient(app, client=("192.168.1.9", 1234))
    assert allowed.get("/health/liveness").status_code == 200
    assert denied.get("/health/liveness").status_code == 403


def test_sensitive_path_blocked_with_unified_contract() -> None:
    app = _app(SecurityConfig())
    client = TestClient(app, client=("10.1.2.3", 1234))
    response = client.get("/gyl/critical_value/execute_sql")
    assert response.status_code == 403
    body = response.json()
    assert body["error"]["code"] == "forbidden"
    assert body["error"]["message"] == "访问被拒绝"
    assert body["error"]["request_id"]
    assert response.headers["x-request-id"] == body["error"]["request_id"]


def test_disabled_security_passes_everything() -> None:
    config = SecurityConfig(
        enabled=False,
        allowed_cidrs=(ipaddress.ip_network("10.0.0.0/8"),),
        blocked_path_keywords=("execute_sql",),
    )
    client = TestClient(_app(config), client=("192.168.1.9", 1234))
    assert client.get("/health/liveness").status_code == 200
    assert client.get("/gyl/critical_value/execute_sql").status_code == 200
