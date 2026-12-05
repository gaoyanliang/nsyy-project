"""底座生命周期回归：原地配置后所有引用方持有同一已配置对象。

锁定 2026-12-02 的 P0 缺陷：``configure_database`` / ``configure_redis``
曾在 lifespan 里整体替换全局对象，导致 app_version router、就绪探针、
DR redis_store 持有 import 时绑定的未配置旧实例（查询恒失败、readiness 503）。

关键：这些用例用 ``with TestClient(app)`` 真正触发 lifespan —— 旧测试用
``TestClient(app)`` 不触发，才让该缺陷漏检。
"""

from __future__ import annotations

from unittest.mock import patch

from fastapi.testclient import TestClient

from gylapi.core.config import get_settings
from gylapi.main import create_app


class _FakeCursor:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, *args, **kwargs):
        pass

    def fetchone(self):
        return (1,)

    def fetchall(self):
        return [(1,)]


class _FakeConn:
    def cursor(self):
        return _FakeCursor()

    def close(self):
        pass


class _FakePool:
    def connection(self):
        return _FakeConn()

    def close(self):
        pass


class _FakeRedis:
    def ping(self):
        return True

    def close(self):
        pass


def _settings(**overrides):
    """从默认配置派生一个只改开关的 Settings，不触碰口令字段。"""
    return get_settings().model_copy(update=overrides)


def test_db_reference_stable_and_ready_after_lifespan(monkeypatch) -> None:
    """DB 原地配置：router 与探针持有启动前同一对象，且 readiness 200。"""
    monkeypatch.setenv("GYL_FEATURE_APP_VERSION", "true")
    from gylapi.api.app_version import router as av_router
    from gylapi.core import db as dbmod

    settings = _settings(db_enabled=True, db_user="u", db_host="127.0.0.1")
    app = create_app(settings=settings)
    bound_before = av_router.db

    with patch("dbutils.pooled_db.PooledDB", return_value=_FakePool()):
        with TestClient(app) as client:
            assert av_router.db is bound_before, "router 引用不应被 lifespan 替换"
            assert av_router.db is dbmod.db, "router 与全局底座应是同一对象"
            assert av_router.db.configured is True, "router 对象必须已被配置"
            ready = client.get("/health/readiness")
            assert ready.status_code == 200, ready.text
            assert ready.json()["status"] == "ready"

            # 成功路径：DB 已配置时 app_version 返回真实数据（不再恒失败）
            with patch.object(
                av_router.db,
                "query_one",
                return_value={"type": "ios", "detail": "1.0", "version": "9.9"},
            ):
                resp = client.get("/app_version/query_app_version/ios/1.0")
            body = resp.json()
            assert body["code"] == 20000
            assert body["res"] == "app 版本信息查询成功"
            assert body["data"]["version"] == "9.9"


def test_redis_reference_stable_after_lifespan(monkeypatch) -> None:
    """Redis 原地配置：DR redis_store 与全局底座持有同一已配置对象。"""
    monkeypatch.setenv("GYL_FEATURE_DISCHARGE_RISK", "true")
    from gylapi.api.discharge_risk import redis_store
    from gylapi.core import redis as redis_mod

    settings = _settings(redis_enabled=True, redis_host="127.0.0.1")
    app = create_app(settings=settings)
    bound_before = redis_store.redis_client

    with patch("redis.Redis", return_value=_FakeRedis()):
        with TestClient(app) as client:
            assert redis_store.redis_client is bound_before, "DR 引用不应被替换"
            assert redis_store.redis_client is redis_mod.redis_client
            assert redis_store.redis_client.configured is True
            ready = client.get("/health/readiness")
            assert ready.status_code == 200, ready.text
            checks = {c["name"]: c["ok"] for c in ready.json()["checks"]}
            assert checks.get("redis") is True


def test_shift_change_gate_marks_not_ready_when_deps_missing(monkeypatch) -> None:
    """SHIFT_CHANGE 开启但 DB/Redis/HIS 依赖缺失时，readiness 必须 not_ready。"""
    monkeypatch.setenv("GYL_FEATURE_SHIFT_CHANGE", "true")
    settings = _settings(db_enabled=False, redis_enabled=False, his_pg_enabled=False)
    with TestClient(create_app(settings=settings)) as client:
        ready = client.get("/health/readiness")
        assert ready.status_code == 503, ready.text
        assert ready.json()["status"] == "not_ready"
        probe = [c for c in ready.json()["checks"] if c["name"] == "shift_change_dependencies"]
        assert probe and probe[0]["ok"] is False
        assert "db" in probe[0]["detail"] and "redis" in probe[0]["detail"] and "his_pg" in probe[0]["detail"]


def test_shift_change_gate_passes_when_deps_configured(monkeypatch) -> None:
    """依赖齐备时不注册失败探针，readiness 保持 ready。"""
    monkeypatch.setenv("GYL_FEATURE_SHIFT_CHANGE", "true")
    settings = _settings(
        db_enabled=True, db_user="u", db_host="127.0.0.1",
        redis_enabled=True, redis_host="127.0.0.1",
        his_pg_enabled=True, his_pg_user="u",
    )
    with patch("dbutils.pooled_db.PooledDB", return_value=_FakePool()):
        with patch("redis.Redis", return_value=_FakeRedis()):
            with TestClient(create_app(settings=settings)) as client:
                ready = client.get("/health/readiness")
                assert ready.status_code == 200, ready.text
                probe = [c for c in ready.json()["checks"] if c["name"] == "shift_change_dependencies"]
                assert probe == [], "依赖齐备时不应注册门禁失败探针"
