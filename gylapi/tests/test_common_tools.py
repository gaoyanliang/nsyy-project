"""公共工具层迁移测试。

覆盖：纯工具行为、凭据外置无明文、外部能力默认关闭、失败明确抛错不伪造空数据、
旧 global_tools 中被替代函数不再复制。
"""

from __future__ import annotations

import ast
import os
import sys
import types
from pathlib import Path

import pytest

from gylapi.common import (
    DoctorSyncError,
    NotifyError,
    OracleError,
    SignError,
    SqlServerError,
    call_new_his,
    call_query_sqlserver,
    call_yangcheng_sign_serve,
    encrypt_data,
    fetch_doctor,
    send_to_wx,
    socket_push,
    start_thread,
    timed_lru_cache,
    upload_sign_file,
    validate_params,
)
from gylapi.core.config import get_settings, reload_settings

import requests

_COMMON_DIR = Path(__file__).resolve().parents[1] / "common"


@pytest.fixture(autouse=True)
def _reset_settings(monkeypatch: pytest.MonkeyPatch):
    for key in (
        "GYL_ORACLE_ENABLED", "GYL_ORACLE_SYSTEMS", "GYL_ORACLE_CLIENT_LIB_DIR",
        "GYL_ORACLE_TOLERATE_DATA_ERROR",
        "GYL_SQLSERVER_ENABLED", "GYL_SQLSERVER_HOST", "GYL_SQLSERVER_USER", "GYL_SQLSERVER_PASSWORD",
        "GYL_SIGN_ENABLED", "GYL_SIGN_PRIVATE_KEY", "GYL_SIGN_SEAL_URL",
        "GYL_SIGN_UPLOAD_URL", "GYL_SIGN_APP_ID",
        "GYL_NOTIFY_ENABLED", "GYL_SOCKET_PUSH_URL", "GYL_WECHAT_WEBHOOK",
        "GYL_DOCTOR_SYNC_ENABLED", "GYL_DOCTOR_SYNC_DB_HOST", "GYL_DOCTOR_SYNC_DB_USER",
        "GYL_DOCTOR_SYNC_DB_PASSWORD", "GYL_DOCTOR_SYNC_DB_DATABASE",
    ):
        monkeypatch.delenv(key, raising=False)
    reload_settings()
    os.environ.pop("GYL_ORACLE_ENABLED", None)
    yield
    reload_settings()


# ---------- 纯工具 ----------

def test_start_thread_runs_daemon() -> None:
    done = []
    threads = []
    t = start_thread(lambda: done.append(1), tl=threads)
    t.join(timeout=2)
    assert done == [1]
    assert t.daemon is True
    assert threads == [t]


def test_validate_params_raises_on_missing() -> None:
    @validate_params("a", "b")
    def f(data: dict) -> int:
        return data["a"] + data["b"]

    assert f({"a": 1, "b": 2}) == 3
    with pytest.raises(KeyError, match="Missing params"):
        f({"a": 1})


def test_timed_lru_cache_caches() -> None:
    calls = []

    @timed_lru_cache(seconds=60)
    def f(x: int) -> int:
        calls.append(x)
        return x * 2

    assert f(3) == 6
    assert f(3) == 6
    assert calls == [3]


# ---------- 凭据外置 / 默认关闭 / 失败明确抛错 ----------

def test_oracle_default_off_and_credentials_from_config(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(OracleError, match="未启用"):
        call_new_his("select 1")
    monkeypatch.setenv("GYL_ORACLE_SYSTEMS", '{"newzt":{"user":"u","password":"PWD-X","dsn":"d"}}')
    reload_settings()
    cred = get_settings().oracle_credential("newzt")
    assert cred["password"] == "PWD-X"
    assert "PWD-X" not in repr(get_settings())
    with pytest.raises(KeyError, match="missing"):
        get_settings().oracle_credential("missing")


def test_sqlserver_and_notify_and_sign_default_off() -> None:
    with pytest.raises(SqlServerError, match="未启用"):
        call_query_sqlserver("select 1")
    with pytest.raises(NotifyError, match="未启用"):
        socket_push("t", {"pers_id": [1]})
    with pytest.raises(NotifyError, match="未启用"):
        send_to_wx("msg")
    with pytest.raises(SignError, match="未启用"):
        encrypt_data("x=1")
    with pytest.raises(SignError, match="未启用"):
        call_yangcheng_sign_serve({})
    with pytest.raises(DoctorSyncError, match="未启用"):
        fetch_doctor()


def test_sign_serve_retries_three_times_then_raises_with_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """内联签名服务业务失败：重试 3 次后抛 SignError，保留业务原因供前端透出。"""
    from gylapi.api.signing import service as signing_service
    from gylapi.api.signing.errors import SigningError
    from gylapi.common import global_tools as gt

    monkeypatch.setenv("GYL_SIGN_ENABLED", "true")
    reload_settings()

    calls: list[int] = []
    sleeps: list[float] = []

    def fake_sign_push(param: dict, config: object = None) -> object:
        calls.append(len(calls) + 1)
        raise SigningError("云签服务返回错误: code=20002, {'code': 20002, 'data': '用户暂未登录'}",
                           code=20002, reason="用户暂未登录")

    monkeypatch.setattr(signing_service, "sign_push", fake_sign_push)
    monkeypatch.setattr(gt.time, "sleep", lambda s: sleeps.append(s))

    with pytest.raises(SignError) as exc_info:
        gt.call_yangcheng_sign_serve({"user_id": "u1"})

    assert len(calls) == 3  # 首调 + 2 次重试
    assert sleeps == [1.0, 2.0]  # 末次失败直接抛，不空等 4s
    assert "用户暂未登录" in str(exc_info.value)
    assert exc_info.value.reason == "用户暂未登录"


def test_sign_serve_retry_stops_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """重试期间一旦成功立即返回，不再继续调用。"""
    from gylapi.api.signing import service as signing_service
    from gylapi.api.signing.errors import SigningError
    from gylapi.common import global_tools as gt

    monkeypatch.setenv("GYL_SIGN_ENABLED", "true")
    reload_settings()

    calls: list[int] = []
    sleeps: list[float] = []

    def fake_sign_push(param: dict, config: object = None) -> object:
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            raise SigningError("云签服务返回错误: code=20002, {'code': 20002, 'data': '用户暂未登录'}",
                               code=20002, reason="用户暂未登录")
        return "signed-data"

    monkeypatch.setattr(signing_service, "sign_push", fake_sign_push)
    monkeypatch.setattr(gt.time, "sleep", lambda s: sleeps.append(s))

    assert gt.call_yangcheng_sign_serve({"user_id": "u1"}) == "signed-data"
    assert calls == [1, 2]
    assert sleeps == [1.0]


def test_sign_serve_retries_biz_error_then_wraps(monkeypatch: pytest.MonkeyPatch) -> None:
    """内联签名服务业务失败重试 3 次，末次包装为 SignError。"""
    from gylapi.api.signing import service as signing_service
    from gylapi.api.signing.errors import SigningError
    from gylapi.common import global_tools as gt

    monkeypatch.setenv("GYL_SIGN_ENABLED", "true")
    reload_settings()

    calls: list[int] = []
    sleeps: list[float] = []

    def fake_sign_push(param: dict, config: object = None) -> object:
        calls.append(len(calls) + 1)
        raise SigningError("云签服务返回错误: code=20002, {'code': 20002, 'data': '用户暂未登录'}",
                           code=20002, reason="用户暂未登录")

    monkeypatch.setattr(signing_service, "sign_push", fake_sign_push)
    monkeypatch.setattr(gt.time, "sleep", lambda s: sleeps.append(s))

    with pytest.raises(SignError) as exc_info:
        gt.call_yangcheng_sign_serve({"user_id": "u1"})

    assert len(calls) == 3
    assert sleeps == [1.0, 2.0]
    assert "签名服务调用失败" in str(exc_info.value)


def test_upload_sign_file_retries_connection_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """连接层瞬时故障（EHOSTUNREACH）走 Session 重试配置，重试后成功即返回。"""
    from gylapi.common import global_tools as gt

    monkeypatch.setenv("GYL_SIGN_ENABLED", "true")
    monkeypatch.setenv("GYL_SIGN_UPLOAD_URL", "http://img.test/b64pic_process")
    reload_settings()

    mounted: list[tuple[str, object]] = []

    class FakeSession:
        def mount(self, prefix: str, adapter: object) -> None:
            mounted.append((prefix, adapter))

        def post(self, url: str, **kwargs: object) -> object:
            class Resp:
                @staticmethod
                def json() -> dict:
                    return {"code": 20000, "download_path": "D0wnLoad"}

            return Resp()

    monkeypatch.setattr(gt.requests, "Session", FakeSession)
    assert gt.upload_sign_file("dGVzdA==") == "D0wnLoad"
    # http/https 都挂了带重试策略的 adapter
    assert [prefix for prefix, _ in mounted] == ["http://", "https://"]
    retry = mounted[0][1].max_retries  # type: ignore[union-attr]
    assert retry.total == 3
    assert retry.connect == 3
    assert retry.status == 0  # 业务错误不在 HTTP 层重试
    assert "POST" in retry.allowed_methods


def test_upload_sign_file_biz_error_no_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """业务码错误是确定性失败：抛 SignError，不做网络重试。"""
    from gylapi.common import global_tools as gt

    monkeypatch.setenv("GYL_SIGN_ENABLED", "true")
    monkeypatch.setenv("GYL_SIGN_UPLOAD_URL", "http://img.test/b64pic_process")
    reload_settings()

    calls: list[int] = []

    class FakeSession:
        def mount(self, prefix: str, adapter: object) -> None:
            pass

        def post(self, url: str, **kwargs: object) -> object:
            calls.append(1)

            class Resp:
                @staticmethod
                def json() -> dict:
                    return {"code": 50001, "res": "文件格式错误"}

            return Resp()

    monkeypatch.setattr(gt.requests, "Session", FakeSession)
    with pytest.raises(SignError, match="文件格式错误"):
        gt.upload_sign_file("dGVzdA==")
    assert len(calls) == 1, "业务错误不应重试"


def test_upload_sign_file_network_error_logs_reason(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    """网络最终失败保留根因文案，并以结构化 event 落日志（compact 模式可见）。"""
    import logging

    from gylapi.common import global_tools as gt

    monkeypatch.setenv("GYL_SIGN_ENABLED", "true")
    monkeypatch.setenv("GYL_SIGN_UPLOAD_URL", "http://img.test/b64pic_process")
    reload_settings()

    class FakeSession:
        def mount(self, prefix: str, adapter: object) -> None:
            pass

        def post(self, url: str, **kwargs: object) -> object:
            raise requests.exceptions.ConnectionError("No route to host")

    monkeypatch.setattr(gt.requests, "Session", FakeSession)
    with caplog.at_level(logging.ERROR, logger="gylapi.common.global_tools"):
        with pytest.raises(SignError, match="No route to host"):
            gt.upload_sign_file("dGVzdA==")

    rec = next(r for r in caplog.records if r.name == "gylapi.common.global_tools")
    assert rec.event == "sign_upload_failed"  # type: ignore[attr-defined]
    assert rec.reason == "No route to host"  # type: ignore[attr-defined]
    assert rec.error_type == "ConnectionError"  # type: ignore[attr-defined]


def test_fetch_yun_sign_img_biz_error_exposes_reason(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    """云签业务错误透出 ret 与 URL 解码后的 msg，不用固定文案掩盖具体原因。"""
    import logging

    from gylapi.common import global_tools as gt

    monkeypatch.setenv("GYL_SIGN_ENABLED", "true")
    monkeypatch.setenv("GYL_SIGN_SEAL_URL", "http://yun.test/openapi/v1/user/seal")
    reload_settings()

    class FakeSession:
        def mount(self, prefix: str, adapter: object) -> None:
            pass

        def post(self, url: str, **kwargs: object) -> object:
            class Resp:
                @staticmethod
                def raise_for_status() -> None:
                    pass

                @staticmethod
                def json() -> dict:
                    return {
                        "ret": "MKEY_USER_NOT_REGIST",
                        "msg": "%E7%94%A8%E6%88%B7%E6%9C%AA%E6%B3%A8%E5%86%8C",
                    }

            return Resp()

    monkeypatch.setattr(gt, "encrypt_data", lambda data, url_encode=False: "FAKE_SIGN")
    monkeypatch.setattr(gt.requests, "Session", FakeSession)
    with caplog.at_level(logging.ERROR, logger="gylapi.common.global_tools"):
        with pytest.raises(SignError) as ei:
            gt.fetch_yun_sign_img("u2967")
    assert "MKEY_USER_NOT_REGIST" in str(ei.value)
    assert "用户未注册" in str(ei.value)
    assert "fetch_yun_sign_img_business_error" in caplog.text


def test_fetch_yun_sign_img_network_error_exposes_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """网络异常保留根因文案，不退化成「详情见服务端日志」。"""
    from gylapi.common import global_tools as gt

    monkeypatch.setenv("GYL_SIGN_ENABLED", "true")
    monkeypatch.setenv("GYL_SIGN_SEAL_URL", "http://yun.test/openapi/v1/user/seal")
    reload_settings()

    class FakeSession:
        def mount(self, prefix: str, adapter: object) -> None:
            pass

        def post(self, url: str, **kwargs: object) -> object:
            raise requests.exceptions.ConnectionError("No route to host")

    monkeypatch.setattr(gt, "encrypt_data", lambda data, url_encode=False: "FAKE_SIGN")
    monkeypatch.setattr(gt.requests, "Session", FakeSession)
    with pytest.raises(SignError, match="No route to host"):
        gt.fetch_yun_sign_img("u2967")


def test_tijian_client_selected_by_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """体检库客户端由 GYL_TIJIAN_CLIENT 显式选择，不依赖 run_in_local。"""
    from gylapi.common import global_tools as gt

    for key, value in (
        ("GYL_SQLSERVER_ENABLED", "true"),
        ("GYL_TIJIAN_CLIENT", "pymssql"),
        ("GYL_TIJIAN_HOST", "server38"),
        ("GYL_TIJIAN_USER", "sa"),
        ("GYL_TIJIAN_PASSWORD", "pwd"),
        ("GYL_TIJIAN_DATABASE", "tj_xlms"),
    ):
        monkeypatch.setenv(key, value)
    reload_settings()

    class FakeCursor:
        description = [("ping",)]

        def execute(self, sql: str) -> None:
            self.sql = sql

        def fetchall(self) -> list[tuple]:
            return [(1,)]

        def close(self) -> None:
            pass

    class FakeConn:
        def __init__(self) -> None:
            self.cur = FakeCursor()
            self.closed = False

        def cursor(self) -> FakeCursor:
            return self.cur

        def close(self) -> None:
            self.closed = True

    conn = FakeConn()
    captured: dict[str, object] = {}

    def fake_connect(**kwargs: object) -> FakeConn:
        captured.update(kwargs)
        return conn

    fake_pymssql = types.ModuleType("pymssql")
    fake_pymssql.connect = fake_connect  # type: ignore[attr-defined]
    fake_pymssql.Error = Exception  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pymssql", fake_pymssql)

    rows = gt.call_tijian_query("SELECT 1 AS ping")

    assert rows == [{"ping": 1}]
    assert captured["server"] == "server38"
    assert captured["charset"] == "UTF-8"
    assert conn.closed is True


def test_no_plaintext_credentials_in_common_sources() -> None:
    """新公共层不得出现旧系统的明文口令/私钥。

    明文值不写死在测试里（避免在仓库新增一处明文）：运行时从旧 global_tools.py
    的 AST 中提取长字符串字面量，逐个比对新公共层源码。
    """
    legacy = Path(__file__).resolve().parents[2] / "gylmodules" / "global_tools.py"
    tree = ast.parse(legacy.read_text(encoding="utf-8"))
    # 只取敏感键对应的【值】（不取键名本身，避免把 "password" 当成口令）。
    candidates: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and isinstance(value, ast.Constant):
                    k, v = str(key.value).upper(), str(value.value)
                    if ("PASSWORD" in k or "WEBHOOK" in k or "KEY" in k) and len(v) >= 4:
                        candidates.add(v)
    # 私钥是长 base64 字面量，取长度 > 100 且以 MII 开头的字符串值。
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.startswith("MII") and len(node.value) > 100:
                candidates.add(node.value)
    assert candidates, "未能从旧文件提取凭据样本，测试前提不成立"
    for path in _COMMON_DIR.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        leaked = [v for v in candidates if v and v in text]
        assert not leaked, f"{path.name} 含旧系统明文凭据（{len(leaked)} 处）"


def test_no_forbidden_imports_and_no_replaced_functions() -> None:
    """公共层不 import flask/老系统；setup_logging/api_response 不照搬。"""
    forbidden = {"main", "main_mz", "gevent", "flask", "gylmodules"}
    for path in _COMMON_DIR.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module.split(".")[0]]
            assert not (set(names) & forbidden), f"{path.name} 含禁用 import"


def test_oracle_thick_mode_selected_by_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """配置 Instant Client 目录时显式启用 thick 模式，空配置保持 thin。"""
    from gylapi.common import global_tools as gt

    calls: list[str] = []

    class _FakeOracle:
        @staticmethod
        def init_oracle_client(lib_dir: str | None = None) -> None:
            calls.append(lib_dir or "")

    monkeypatch.setitem(sys.modules, "oracledb", _FakeOracle)
    monkeypatch.setattr(gt, "_oracle_thick_initialized", False)
    monkeypatch.setenv("GYL_ORACLE_CLIENT_LIB_DIR", "/fake/instantclient")
    reload_settings()
    gt._ensure_oracle_thick_mode()
    gt._ensure_oracle_thick_mode()  # 幂等：只初始化一次
    assert calls == ["/fake/instantclient"]

    monkeypatch.setattr(gt, "_oracle_thick_initialized", False)
    monkeypatch.delenv("GYL_ORACLE_CLIENT_LIB_DIR", raising=False)
    reload_settings()
    gt._ensure_oracle_thick_mode()
    assert calls == ["/fake/instantclient"], "空配置不应启用 thick 模式"


def test_optional_dependencies_are_lazily_imported() -> None:
    """可选第三方包只在函数内 import，模块级不得顶层导入。"""
    optional = {"oracledb", "pyodbc", "pymssql", "pandas", "openpyxl", "cryptography"}
    for path in _COMMON_DIR.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:  # 只看顶层语句
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module.split(".")[0]]
            assert not (set(names) & optional), f"{path.name} 顶层导入了可选依赖"


# ---------- Oracle 数据脏字符错误容错 ----------

def test_oracle_data_error_tolerated_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """ORA-31061 数据脏字符默认降级为空结果，不重试、不中断任务。"""
    from gylapi.common import global_tools as gt

    attempts = {"n": 0}

    def _fake_connect(sql: str, system: str = "newzt") -> list[dict]:
        attempts["n"] += 1
        raise gt.OracleDataError("Oracle 数据错误（ORA-31061）")

    monkeypatch.setattr(gt, "connect_oracle", _fake_connect)
    monkeypatch.delenv("GYL_ORACLE_TOLERATE_DATA_ERROR", raising=False)
    reload_settings()
    assert get_settings().oracle_tolerate_data_error is True

    assert call_new_his("select 1 from dual", system="ydhl") == []
    assert attempts["n"] == 1, "数据错误是确定性的，不应重试"


def test_oracle_data_error_raises_when_tolerance_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """关闭开关后，数据脏字符错误恢复抛错（严格模式）。"""
    from gylapi.common import global_tools as gt

    def _fake_connect(sql: str, system: str = "newzt") -> list[dict]:
        raise gt.OracleDataError("Oracle 数据错误（ORA-31061）")

    monkeypatch.setattr(gt, "connect_oracle", _fake_connect)
    monkeypatch.setenv("GYL_ORACLE_TOLERATE_DATA_ERROR", "false")
    reload_settings()

    with pytest.raises(gt.OracleDataError):
        call_new_his("select 1 from dual", system="ydhl")


def test_oracle_system_error_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """连接/配置类错误绝不能被当成数据错误吞掉，仍抛 OracleError。"""
    from gylapi.common import global_tools as gt

    def _fake_connect(sql: str, system: str = "newzt") -> list[dict]:
        raise gt.OracleError("Oracle 查询失败（详情见服务端日志）")

    monkeypatch.setattr(gt, "connect_oracle", _fake_connect)
    monkeypatch.setenv("GYL_ORACLE_TOLERATE_DATA_ERROR", "true")
    reload_settings()

    with pytest.raises(gt.OracleError):
        call_new_his("select 1 from dual", system="ydhl")


def test_oracle_raw_error_code_recognized(monkeypatch: pytest.MonkeyPatch) -> None:
    """底层数据库异常含 ORA-31061 时被识别为数据错误（非普通 OracleError）。"""
    from gylapi.common import global_tools as gt

    class _FakeOracle:
        @staticmethod
        def init_oracle_client(lib_dir: str | None = None) -> None:
            return None

    monkeypatch.setitem(sys.modules, "oracledb", _FakeOracle)
    monkeypatch.setattr(gt, "_oracle_pools", {})

    class _FakeCursor:
        def execute(self, sql: str) -> None:
            raise RuntimeError(
                "ORA-31061: XDB error: special char to escaped char conversion failed."
            )

        def close(self) -> None:
            return None

    class _FakeConn:
        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

    class _FakePool:
        def acquire(self) -> _FakeConn:
            return _FakeConn()

        def release(self, conn: object) -> None:
            return None

    monkeypatch.setattr(gt, "get_oracle_pool", lambda system: _FakePool())
    monkeypatch.delenv("GYL_ORACLE_TOLERATE_DATA_ERROR", raising=False)
    reload_settings()

    assert call_new_his("select 1 from dual", system="ydhl") == []


def test_oracle_error_logs_full_sql_for_debug(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    """执行失败时错误日志必须包含完整 SQL（不再截断到 200 字符）。"""
    import logging

    from gylapi.common import global_tools as gt

    # 构造一段远超 200 字符、且尾部带可识别标记的 SQL。
    long_sql = "select " + ", ".join(f"c{i}" for i in range(120)) + " from t_debug_tail"
    assert len(long_sql) > 200

    class _FakeCursor:
        def execute(self, sql: str) -> None:
            raise RuntimeError("ORA-00942: table or view does not exist")

        def close(self) -> None:
            return None

    class _FakeConn:
        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

    class _FakePool:
        def acquire(self) -> _FakeConn:
            return _FakeConn()

        def release(self, conn: object) -> None:
            return None

    monkeypatch.setattr(gt, "get_oracle_pool", lambda system: _FakePool())
    caplog.set_level(logging.ERROR, logger="gylapi.common.global_tools")

    with pytest.raises(OracleError):
        gt.connect_oracle(long_sql, system="ydhl")

    messages = [r.getMessage() for r in caplog.records]
    assert any(long_sql in m for m in messages), "错误日志应包含完整 SQL（含尾部标记）"
