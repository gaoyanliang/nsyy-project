"""阶段 1 底座测试：config / db / redis 行为契约。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from pymysql.err import OperationalError

from gylapi.core.config import Settings
from gylapi.core.db import Database
from gylapi.core.redis import RedisClient
from gylapi.health import ProbeResult, readiness_registry
from gylapi.main import create_app


def test_settings_defaults_are_safe() -> None:
    s = Settings()
    assert s.db_enabled is False
    assert s.redis_enabled is False
    assert s.db_password.get_secret_value() == ""
    assert s.redis_password.get_secret_value() == ""
    assert s.db_slow_ms == 500
    assert s.db_retries == 2


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GYL_DB_ENABLED", "true")
    monkeypatch.setenv("GYL_DB_HOST", "db.internal")
    monkeypatch.setenv("GYL_DB_PASSWORD", "external-secret")
    monkeypatch.setenv("GYL_REDIS_DB", "3")
    s = Settings()
    assert s.db_enabled is True
    assert s.db_host == "db.internal"
    assert s.db_password.get_secret_value() == "external-secret"
    assert s.redis_db == 3
    # 口令解包只发生在连接参数中，且不进入 repr
    assert "external-secret" not in repr(s)
    assert s.db_connect_kwargs()["password"] == "external-secret"


def test_db_disabled_raises_explicitly() -> None:
    db = Database(Settings(db_enabled=False))
    with pytest.raises(Exception):  # DatabaseUnavailable
        db.configure()
    with pytest.raises(Exception):
        db.ping()


def test_db_write_execute_rolls_back_and_raises() -> None:
    calls: dict[str, int] = {"commit": 0, "rollback": 0, "close": 0, "execute": 0}

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            calls["execute"] += 1
            raise RuntimeError("bad sql")

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def commit(self):
            calls["commit"] += 1

        def rollback(self):
            calls["rollback"] += 1

        def close(self):
            calls["close"] += 1

    db = Database(Settings(db_enabled=True, db_user="u"))
    db._pool = type("P", (), {"connection": staticmethod(lambda: FakeConn())})()
    with pytest.raises(Exception):  # DatabaseError
        db.execute("INSERT INTO t VALUES (%s)", (1,))
    assert calls["execute"] == 1, "写操作不得自动重试"
    assert calls["rollback"] == 1
    assert calls["commit"] == 0
    assert calls["close"] == 1


def test_db_execute_many_success_commits_once() -> None:
    calls: dict[str, int] = {"commit": 0, "executemany": 0, "close": 0}

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def executemany(self, sql, params=None):
            calls["executemany"] += 1
            assert params == [(1, "a"), (2, "b")]
            return 2

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def commit(self):
            calls["commit"] += 1

        def close(self):
            calls["close"] += 1

    db = Database(Settings(db_enabled=True, db_user="u"))
    db._pool = type("P", (), {"connection": staticmethod(lambda: FakeConn())})()
    assert db.execute_many("INSERT INTO t VALUES (%s, %s)", [(1, "a"), (2, "b")]) == 2
    assert calls == {"commit": 1, "executemany": 1, "close": 1}


def test_db_execute_many_failure_rolls_back_no_retry() -> None:
    calls: dict[str, int] = {"rollback": 0, "executemany": 0}

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def executemany(self, sql, params=None):
            calls["executemany"] += 1
            raise RuntimeError("bulk insert failed")

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def rollback(self):
            calls["rollback"] += 1

        def close(self):
            pass

    db = Database(Settings(db_enabled=True, db_user="u"))
    db._pool = type("P", (), {"connection": staticmethod(lambda: FakeConn())})()
    with pytest.raises(Exception):  # DatabaseError
        db.execute_many("INSERT INTO t VALUES (%s)", [(1,)])
    assert calls == {"rollback": 1, "executemany": 1}, "批量写失败不得重试"


def test_db_execute_many_transactional_commits_once_and_rolls_back_on_failure() -> None:
    """多批写必须共用一个事务：全成功一次 commit，任一批失败整体 rollback。"""
    calls: dict[str, int] = {"commit": 0, "rollback": 0, "executemany": 0, "close": 0}

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def executemany(self, sql, params=None):
            calls["executemany"] += 1
            if calls["executemany"] == 2:
                raise RuntimeError("second batch failed")
            return len(params or [])

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def commit(self):
            calls["commit"] += 1

        def rollback(self):
            calls["rollback"] += 1

        def close(self):
            calls["close"] += 1

    db = Database(Settings(db_enabled=True, db_user="u"))
    db._pool = type("P", (), {"connection": staticmethod(lambda: FakeConn())})()
    with pytest.raises(Exception):  # DatabaseError
        db.execute_many_transactional([
            ("INSERT INTO a VALUES (%s)", [(1,)]),
            ("INSERT INTO b VALUES (%s)", [(2,)]),
            ("INSERT INTO c VALUES (%s)", [(3,)]),
        ])
    # 第二批失败后不再执行第三批，整体回滚、不提交
    assert calls["executemany"] == 2
    assert calls["rollback"] == 1
    assert calls["commit"] == 0
    assert calls["close"] == 1


def test_db_execute_many_transactional_success_single_commit() -> None:
    calls: dict[str, int] = {"commit": 0, "executemany": 0, "close": 0}

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def executemany(self, sql, params=None):
            calls["executemany"] += 1
            return len(params or [])

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def commit(self):
            calls["commit"] += 1

        def close(self):
            calls["close"] += 1

    db = Database(Settings(db_enabled=True, db_user="u"))
    db._pool = type("P", (), {"connection": staticmethod(lambda: FakeConn())})()
    db.execute_many_transactional([
        ("INSERT INTO a VALUES (%s)", [(1,)]),
        ("INSERT INTO b VALUES (%s)", [(2,)]),
    ])
    assert calls == {"commit": 1, "executemany": 2, "close": 1}


def test_db_read_query_retries_then_raises() -> None:
    calls: dict[str, int] = {"execute": 0}

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            calls["execute"] += 1
            raise OperationalError(2006, "MySQL server has gone away")

        def fetchone(self):
            return None

        def fetchall(self):
            return []

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def close(self):
            pass

    db = Database(Settings(db_enabled=True, db_user="u", db_retries=2))
    db._pool = type("P", (), {"connection": staticmethod(lambda: FakeConn())})()
    with pytest.raises(Exception):  # DatabaseError
        db.query_one("SELECT 1")
    assert calls["execute"] == 3, "连接类错误应重试 retries+1 次"


def test_db_query_deterministic_error_does_not_retry() -> None:
    """TypeError/SQL 参数类确定性错误重试无意义，只执行一次并立即抛错。"""
    calls: dict[str, int] = {"execute": 0}

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            calls["execute"] += 1
            raise TypeError("bad params")

        def fetchone(self):
            return None

        def fetchall(self):
            return []

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def close(self):
            pass

    db = Database(Settings(db_enabled=True, db_user="u", db_retries=2))
    db._pool = type("P", (), {"connection": staticmethod(lambda: FakeConn())})()
    with pytest.raises(Exception):  # DatabaseError
        db.query_one("SELECT 1")
    assert calls["execute"] == 1, "确定性错误不应重试，避免重复刷日志"


def test_redis_disabled_raises_explicitly() -> None:
    r = RedisClient(Settings(redis_enabled=False))
    with pytest.raises(Exception):  # RedisUnavailable
        r.configure()
    with pytest.raises(Exception):
        r.ping()


def test_lifespan_registers_probes_only_when_enabled() -> None:
    # 未启用：create_app 不触发 lifespan，readiness 仍 ready
    client = TestClient(create_app())
    assert client.get("/health/readiness").json()["status"] == "ready"

    # 用一个启用但连接必然失败的探针工厂，验证注册与未就绪
    s = Settings(db_enabled=True, db_host="127.0.0.1", db_port=1, db_user="u", db_retries=0)
    with TestClient(create_app(settings=s)) as c:
        body = c.get("/health/readiness").json()
        assert body["status"] == "not_ready"
        names = {item["name"] for item in body["checks"]}
        assert "db" in names
    # lifespan 退出后探针注销
    assert "db" not in readiness_registry._probes
