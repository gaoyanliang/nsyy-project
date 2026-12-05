"""外部 HIS PG 只读客户端测试。

验证：默认关闭不误连、凭据外置无硬编码、参数绑定防注入、失败明确抛错
（不静默返回 [] 伪造空数据）、慢查询日志不记参数值。
"""

from __future__ import annotations

import logging
import os

import pytest

from gylapi.common import global_tools
from gylapi.core.config import get_settings, reload_settings


@pytest.fixture(autouse=True)
def _reset_settings(monkeypatch: pytest.MonkeyPatch):
    keys = (
        "GYL_HIS_PG_ENABLED",
        "GYL_HIS_PG_HOST",
        "GYL_HIS_PG_PORT",
        "GYL_HIS_PG_DBNAME",
        "GYL_HIS_PG_USER",
        "GYL_HIS_PG_PASSWORD",
        "GYL_HIS_PG_RETRIES",
    )
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    reload_settings()
    yield
    # teardown：先清掉本 fixture 设过的环境变量再清缓存。
    # 顺序很重要——pytest 的 monkeypatch 恢复发生在 fixture teardown 之后，
    # 仅调用 reload_settings() 会在此刻仍读到 enabled=true，污染后续模块。
    for key in keys:
        os.environ.pop(key, None)
    reload_settings()


class _FakeCursor:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.executed: list[tuple] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, args=None):
        self.executed.append((sql, args))

    def fetchall(self):
        return self.rows


class _FakeConn:
    def __init__(self, rows: list[dict]) -> None:
        self.cur = _FakeCursor(rows)
        self.closed = False

    def cursor(self, **kwargs):
        return self.cur

    def close(self):
        self.closed = True


def test_disabled_by_default_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(global_tools.HisPgError, match="未启用"):
        global_tools.call_new_his_pg("select 1")


def test_credentials_come_from_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GYL_HIS_PG_HOST", "his.internal")
    monkeypatch.setenv("GYL_HIS_PG_PORT", "6543")
    monkeypatch.setenv("GYL_HIS_PG_DBNAME", "hisdb")
    monkeypatch.setenv("GYL_HIS_PG_USER", "reader")
    monkeypatch.setenv("GYL_HIS_PG_PASSWORD", "secret-value")
    reload_settings()
    kwargs = get_settings().his_pg_connect_kwargs()
    assert kwargs["host"] == "his.internal"
    assert kwargs["port"] == 6543
    assert kwargs["dbname"] == "hisdb"
    assert kwargs["password"] == "secret-value"
    assert isinstance(kwargs["connect_timeout"], int)  # psycopg2 不接受 float
    # 口令只在 kwargs 中，配置对象本身以 SecretStr 持有
    assert "secret-value" not in repr(get_settings())


def test_query_binds_args_and_returns_dicts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GYL_HIS_PG_ENABLED", "true")
    reload_settings()
    conn = _FakeConn([{"bingrenxx": "001"}, {"bingrenxx": "002"}])
    monkeypatch.setattr(global_tools.psycopg2, "connect", lambda **kwargs: conn)

    rows = global_tools.call_new_his_pg("select * from t where id = %s", ("001",))
    assert rows == [{"bingrenxx": "001"}, {"bingrenxx": "002"}]
    # 第 1 条是 statement_timeout，第 2 条才是业务 SQL
    assert conn.cur.executed[1] == ("select * from t where id = %s", ("001",))
    assert conn.closed is True


def test_injection_value_not_in_sql(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GYL_HIS_PG_ENABLED", "true")
    reload_settings()
    conn = _FakeConn([])
    monkeypatch.setattr(global_tools.psycopg2, "connect", lambda **kwargs: conn)
    payload = "001' OR 1=1 --"
    global_tools.call_new_his_pg("select * from t where id = %s", (payload,))
    assert payload not in conn.cur.executed[1][0]
    assert conn.cur.executed[1][1] == (payload,)


def test_failure_raises_instead_of_empty_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """关键回归：旧实现失败返回 []，新实现必须明确抛错。"""
    monkeypatch.setenv("GYL_HIS_PG_ENABLED", "true")
    monkeypatch.setenv("GYL_HIS_PG_RETRIES", "1")
    reload_settings()

    def _boom(**kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(global_tools.psycopg2, "connect", _boom)
    monkeypatch.setattr(global_tools.time, "sleep", lambda seconds: None)
    with pytest.raises(global_tools.HisPgError, match="查询失败"):
        global_tools.call_new_his_pg("select 1")


def test_slow_query_log_hides_args(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    monkeypatch.setenv("GYL_HIS_PG_ENABLED", "true")
    monkeypatch.setenv("GYL_HIS_PG_SLOW_MS", "0")
    reload_settings()
    conn = _FakeConn([{"x": 1}])
    monkeypatch.setattr(global_tools.psycopg2, "connect", lambda **kwargs: conn)
    with caplog.at_level(logging.WARNING, logger="gylapi.common.global_tools"):
        global_tools.call_new_his_pg("select * from t where name = %s", ("患者张三",))
    messages = "\n".join(rec.message for rec in caplog.records)
    assert "HIS PG 慢查询" in messages
    assert "患者张三" not in messages
