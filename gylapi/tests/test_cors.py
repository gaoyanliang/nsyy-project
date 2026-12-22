"""开发期 CORS 中间件测试：默认关闭、白名单来源放通、预检应答。"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gylapi.cors import CorsConfig, install_cors


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/rehab/ping")
    async def ping() -> dict[str, str]:
        return {"code": "20000", "res": "pong"}

    return app


def test_default_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GYL_CORS_ORIGINS", raising=False)
    app = _app()
    cfg = install_cors(app)
    assert not cfg.enabled
    client = TestClient(app)
    resp = client.get(
        "/rehab/ping", headers={"Origin": "http://localhost:6060"}
    )
    assert "access-control-allow-origin" not in resp.headers


def test_from_env_parses_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "GYL_CORS_ORIGINS",
        "http://localhost:6060, http://127.0.0.1:6060/",
    )
    cfg = CorsConfig.from_env()
    assert cfg.origins == ("http://localhost:6060", "http://127.0.0.1:6060")
    assert cfg.allow_credentials is True


def test_allow_credentials_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GYL_CORS_ORIGINS", "http://localhost:6060")
    monkeypatch.setenv("GYL_CORS_ALLOW_CREDENTIALS", "false")
    assert CorsConfig.from_env().allow_credentials is False


def test_allowlisted_origin_gets_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GYL_CORS_ORIGINS", "http://localhost:6060")
    app = _app()
    install_cors(app)
    client = TestClient(app)
    resp = client.get(
        "/rehab/ping", headers={"Origin": "http://localhost:6060"}
    )
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == "http://localhost:6060"
    assert resp.headers["access-control-allow-credentials"] == "true"


def test_unlisted_origin_gets_no_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GYL_CORS_ORIGINS", "http://localhost:6060")
    app = _app()
    install_cors(app)
    client = TestClient(app)
    resp = client.get(
        "/rehab/ping", headers={"Origin": "https://evil.example.com"}
    )
    assert "access-control-allow-origin" not in resp.headers


def test_preflight_options(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GYL_CORS_ORIGINS", "http://localhost:6060")
    app = _app()
    install_cors(app)
    client = TestClient(app)
    resp = client.options(
        "/rehab/forms/bootstrap",
        headers={
            "Origin": "http://localhost:6060",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,token",
        },
    )
    assert resp.headers["access-control-allow-origin"] == "http://localhost:6060"
    assert resp.headers["access-control-allow-credentials"] == "true"
    allowed_methods = resp.headers["access-control-allow-methods"]
    assert "POST" in allowed_methods
    allowed_headers = resp.headers["access-control-allow-headers"].lower()
    assert "content-type" in allowed_headers
    assert "token" in allowed_headers
