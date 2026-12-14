"""阶段 2 契约测试：shift_change（交接班）域。

验证点：
- feature flag 默认关闭；开启后只注册自包含接口，外部 HIS/签名接口不注册。
- 旧 api_response 契约逐字段一致：成功无 res，失败无 data，HTTP 200。
- 复制的纯函数行为与原实现一致。
- 外部依赖占位显式报错，不静默返回空数据。
"""

from __future__ import annotations

import re
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from gylapi.api.legacy import CODE_OK
from gylapi.api.shift_change import server as scs_server
from gylapi.common import SignError, legacy_global_tools as global_tools
from gylapi.main import create_app
from gylapi.tests.test_contracts import iter_public_routes

MIGRATED_PATHS = {
    "/scs/delete_shift_data",
    "/scs/shift_data",
    "/scs/shift_data_by_key",
    "/scs/new_shift_data",
    "/scs/update_patient_count",
    "/scs/new_shift_bed_data",
    "/scs/query_shift_config",
    "/scs/shift_config",
    "/scs/shift_info",
    "/scs/fourth_surgery",
    "/scs/shift_change_report",
    "/scs/query_patient_info",
    "/scs/fetch_doctor_title",
    "/scs/dept_list",
    "/scs/vip_list",
    "/scs/sign",
    "/scs/refresh_shift_data",
    "/scs/refresh_shift_data_status",
}

NOT_MIGRATED_PATHS: set[str] = set()


def _paths(app) -> set[str]:
    return {path for path, _ in iter_public_routes(app)}


def _app_with_scs(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GYL_FEATURE_SHIFT_CHANGE", "true")
    return create_app()


def test_flag_default_off_no_scs_routes() -> None:
    paths = _paths(create_app())
    assert not any(p.startswith("/scs/") for p in paths)


def test_flag_on_registers_only_self_contained_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(_app_with_scs(monkeypatch))
    assert MIGRATED_PATHS <= paths
    assert not (NOT_MIGRATED_PATHS & paths)


def test_vip_list_contract_has_no_res_field(monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(_app_with_scs(monkeypatch))
    resp = client.post("/scs/vip_list")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"code", "data"}
    assert body["code"] == 20000
    assert body["data"] == {
        "dept_list": [722, 655, 2246, 10000, 2586],
        "pers_list": [9926, 110100],
    }


def test_business_error_contract_has_no_data_field(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BrokenDb:
        def query_one(self, *args, **kwargs):
            raise RuntimeError("DB unavailable")

        def query_all(self, *args, **kwargs):
            raise RuntimeError("DB unavailable")

    # 迁移到全局 db 单例后，直接替换模块的 db 引用即可注入故障。
    monkeypatch.setattr(scs_server, "db", _BrokenDb())
    client = TestClient(_app_with_scs(monkeypatch))
    resp = client.post(
        "/scs/new_shift_data",
        json={"shift_date": "2026-11-29", "patient_ward_id": 123},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"code", "res"}
    assert body["code"] == 50000
    assert "DB unavailable" in body["res"]


def test_query_string_and_body_are_merged(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = {}

    def _fake_query(payload):
        captured.update(payload)
        return {"ok": True}

    monkeypatch.setattr(scs_server, "query_shift_change_date", _fake_query)
    client = TestClient(_app_with_scs(monkeypatch))
    resp = client.post("/scs/shift_data?shift_type=1", json={"shift_date": "2026-11-29"})
    assert resp.json()["data"] == {"ok": True}
    assert captured["shift_type"] == "1"
    assert captured["shift_date"] == "2026-11-29"


def test_copied_pure_functions_behavior() -> None:
    assert scs_server.safe_bed_no(" 12床 ") == "12"
    assert scs_server.safe_bed_no("") == "0"
    assert scs_server.safe_bed_no(None) == "0"


class _CaptureDb:
    """捕获 SQL 与参数，返回空结果集。"""

    def __init__(self, *args, **kwargs):
        self.captured: dict = {}

    def query_all(self, sql, args=None):
        self.captured["sql"] = sql
        self.captured["args"] = args
        return []


def test_shift_change_report_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scs_server, "db", _CaptureDb())
    client = TestClient(_app_with_scs(monkeypatch))
    resp = client.post(
        "/scs/shift_change_report",
        json={"start_date": "2026-11-01", "end_date": "2026-11-30", "shift_type": "1"},
    )
    assert resp.status_code == 200
    body = resp.json()
    # 旧 api_response 契约：成功只有 code/data，无 res
    assert set(body) == {"code", "data"}
    assert body["code"] == CODE_OK
    assert body["data"] == []


def test_shift_change_report_sql_is_parameterized(monkeypatch: pytest.MonkeyPatch) -> None:
    """日期与 shift_type 必须走占位符，字面 % 必须转义，值不得进 SQL。

    非法格式由日期跨度校验拦截（见 test_date_span_and_injection_rejected），
    这里用合法日期验证 SQL 模板本身的参数化契约。
    """
    capture = _CaptureDb()
    monkeypatch.setattr(scs_server, "db", capture)
    client = TestClient(_app_with_scs(monkeypatch))
    start, end = "2026-11-01", "2026-11-30"
    resp = client.post(
        "/scs/shift_change_report",
        json={"start_date": start, "end_date": end, "shift_type": "1"},
    )
    assert resp.status_code == 200
    sql = capture.captured["sql"]
    args = capture.captured["args"]

    # 真实占位符 3 个（用负向后顾排除 %%s 这类转义串）
    assert len(re.findall(r"(?<!%)%s", sql)) == 3
    assert args == (start, end, "1")
    assert start not in sql and end not in sql
    # 3 处 str_to_date 格式串已转义为 %%
    assert sql.count("%%Y-%%m-%%d %%H:%%i:%%s") == 3
    rendered = sql % args
    assert "%Y-%m-%d %H:%i:%s" in rendered
    assert "%%Y" not in rendered


def test_date_span_and_injection_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """注入串/超范围/逆序日期必须在查询前被拒绝，不落到 SQL。"""
    capture = _CaptureDb()
    monkeypatch.setattr(scs_server, "db", capture)
    client = TestClient(_app_with_scs(monkeypatch))
    for payload, keyword in (
        ({"start_date": "2026-11-01' OR 1=1 --", "end_date": "2026-11-30", "shift_type": "1"}, "日期格式"),
        ({"start_date": "2020-01-01", "end_date": "2030-01-01", "shift_type": "1"}, "跨度"),
        ({"start_date": "2026-11-30", "end_date": "2026-11-01", "shift_type": "1"}, "早于"),
    ):
        body = client.post("/scs/shift_change_report", json=payload).json()
        assert body["code"] == 50000
        assert keyword in body["res"]
    # 任一非法请求都没有触发数据库查询
    assert "sql" not in capture.captured


def test_pg_backed_routes_fail_explicitly_when_pg_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """PG 未启用时三个新接口必须返回失败契约，不得伪造空列表/空字典。"""
    # dept_list 先走 Redis 缓存，放行 Redis 让它继续到 PG 查询点（本用例测 PG 缺失）。
    class _FakeRedisClient:
        def get(self, *a, **k):
            return None

        def set(self, *a, **k):
            return True

        def eval(self, *a, **k):
            return 1

        def setnx(self, *a, **k):
            return True

        def expire(self, *a, **k):
            return True

        def delete(self, *a, **k):
            return True

        def setex(self, *a, **k):
            return True

    monkeypatch.setattr(scs_server.redis, "Redis", lambda *a, **k: _FakeRedisClient())
    client = TestClient(_app_with_scs(monkeypatch))
    for path, payload in (
        ("/scs/query_patient_info", {"zhuyuanhao": "001"}),
        ("/scs/dept_list", {"dept_type": 1}),
        ("/scs/fetch_doctor_title", {}),
    ):
        resp = client.post(path, json=payload)
        assert resp.status_code == 200
        body = resp.json()
        assert body["code"] == 50000
        assert "data" not in body
        assert "HIS PG" in body["res"]


def test_query_patient_info_binds_zhuyuanhao(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = {}

    def _fake(sql, args=None):
        captured["sql"], captured["args"] = sql, args
        return [{"patient_name": "张三"}]

    monkeypatch.setattr(scs_server.global_tools, "call_new_his_pg", _fake)
    client = TestClient(_app_with_scs(monkeypatch))
    resp = client.post("/scs/query_patient_info", json={"zhuyuanhao": "001' OR 1=1 --"})
    assert resp.json()["data"] == {"patient_name": "张三"}
    assert "OR 1=1" not in captured["sql"]
    assert captured["args"] == ("001' OR 1=1 --",)


def test_dept_list_binds_dept_type(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = {}

    def _fake(sql, args=None):
        captured["sql"], captured["args"] = sql, args
        return [{"dept_name": "心内科"}]

    monkeypatch.setattr(scs_server.global_tools, "call_new_his_pg", _fake)
    # 缓存 miss 直接查库；用假 redis 避免依赖真实 Redis
    class _NoCacheRedis:
        def __init__(self, *args, **kwargs):
            pass

        def get(self, key):
            return None

        def set(self, key, value, ex=None, nx=False):
            return True

        def eval(self, *args, **kwargs):
            return 1

        def setnx(self, key, value):
            return True

        def expire(self, key, seconds):
            pass

        def setex(self, key, seconds, value):
            pass

        def delete(self, key):
            pass

    monkeypatch.setattr(scs_server.redis, "Redis", _NoCacheRedis)
    client = TestClient(_app_with_scs(monkeypatch))
    resp = client.post("/scs/dept_list", json={"dept_type": "1"})
    assert resp.json()["data"] == [{"dept_name": "心内科"}]
    assert "%s" in captured["sql"]
    assert captured["args"] == ("1",)
    assert "'1'" not in captured["sql"]


def test_external_dependency_placeholder_raises() -> None:
    # PG 与签名已接入真实客户端，未启用时明确抛错，绝不伪造空数据/假签名。
    from gylapi.common import HisPgError

    with pytest.raises(HisPgError, match="未启用"):
        global_tools.call_new_his_pg("select 1")
    with pytest.raises(SignError, match="未启用"):
        global_tools.call_yangcheng_sign_serve({})
    with pytest.raises(SignError, match="未启用"):
        global_tools.fetch_yun_sign_img("U123")
    with pytest.raises(SignError, match="未启用"):
        global_tools.upload_sign_file("dGVzdA==")


class _SignDb:
    """签名链路假 DB：记录 SQL 与参数，不做真实连接。"""

    def __init__(self, *args, **kwargs):
        self.calls = []

    def query_one(self, sql, args=None, **kwargs):
        self.calls.append(("query_one", sql, args))
        return None

    def query_all(self, sql, args=None, **kwargs):
        self.calls.append(("query_all", sql, args))
        return []

    def execute(self, sql, args=None, **kwargs):
        self.calls.append(("execute", sql, args))
        return 1


def _sign_payload(**overrides):
    payload = {
        "shift_date": "2026-12-02",
        "shift_type": 1,
        "shift_classes": 1,
        "dept_id": 100,
        "dept_name": "心内科",
        "sign_type": 1,
        "user_id": "",
        "user_name": "",
        "sign_list": [],
    }
    payload.update(overrides)
    return payload


def _capture_sign_db(monkeypatch):
    db = _SignDb()
    monkeypatch.setattr(scs_server, "db", db)
    return [db]


def test_sign_contract_and_parameterized_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """删除签名（user_id 为空）走完整写库路径，旧契约 + SQL 参数化。"""
    dbs = _capture_sign_db(monkeypatch)
    client = TestClient(_app_with_scs(monkeypatch))
    resp = client.post("/scs/sign", json=_sign_payload())
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"code", "data"}
    assert body["code"] == CODE_OK
    assert body["data"] == []

    writes = [c for db in dbs for c in db.calls if c[0] == "execute"]
    assert writes
    assert "%s" in writes[-1][1]
    assert "2026-12-02" not in writes[-1][1]
    assert "100" not in writes[-1][1]


def test_sign_fails_explicitly_when_sign_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """签名服务未启用时返回失败契约，且绝不写库留下半条签名。"""
    dbs = _capture_sign_db(monkeypatch)
    client = TestClient(_app_with_scs(monkeypatch))
    resp = client.post("/scs/sign", json=_sign_payload(user_id="U123", user_name="张三"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 50000
    assert "data" not in body
    assert "签名" in body["res"]
    assert not [c for db in dbs for c in db.calls if c[0] == "execute"]


def test_sign_img_lookup_sql_is_parameterized(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _SignDb()
    monkeypatch.setattr(scs_server, "db", db)
    malicious = "U1' OR 1=1 --"
    with pytest.raises(SignError, match="未启用"):
        scs_server.get_doctor_sign_img(malicious)
    kind, sql, args = db.calls[0]
    assert kind == "query_one"
    assert "%s" in sql
    assert args == (malicious,)
    assert malicious not in sql


def test_refresh_shift_data_rejects_out_of_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """日期窗口校验在触碰任何 DB/HIS 之前就拒绝，返回旧失败契约。"""
    client = TestClient(_app_with_scs(monkeypatch))
    resp = client.post(
        "/scs/refresh_shift_data",
        json={
            "dept_id": 100,
            "shift_type": 1,
            "shift_date": "2020-01-01",
            "shift_classes": 1,
            "time_slot": "08:00-16:00",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 50000
    assert "data" not in body
    assert "仅支持" in body["res"] or "窗口" in body["res"]


def test_refresh_shift_data_archive_sql_is_parameterized(monkeypatch: pytest.MonkeyPatch) -> None:
    """入口归档校验 SQL 必须参数化，注入值不得进入 SQL 模板。"""
    from gylapi.api.shift_change import task

    captured: dict = {}

    class _ArchiveDb:
        def query_one(self, sql, args=None):
            captured["sql"] = sql
            captured["args"] = args
            return None

        def query_all(self, sql, args=None):
            return []

    monkeypatch.setattr(task, "db", _ArchiveDb())
    monkeypatch.setattr(task, "is_in_transition_period", lambda: False)
    # 用已过去的班次结束时间，避免被"勿刷新未结束班次"校验拦截
    monkeypatch.setattr(task, "get_complete_time_slot", lambda slot: ("2020-01-01 08:00:00", "2020-01-01 16:00:00"))
    monkeypatch.setattr(task, "query_shift_config", lambda dept_id=None: None)
    # 让 oracle/pg 查询走明确的“未启用”异常，避免真的连库
    monkeypatch.setattr(task.global_tools, "call_new_his_pg", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("HIS disabled")))

    # shift_date 必须能被 strptime 解析，才能走到归档 SQL；用 dept_id 作为注入样本。
    # 早班要求 shift_date 为今天，用运行时日期构造。
    today = datetime.now().strftime("%Y-%m-%d")
    malicious_dept = "100 OR 1=1 --"
    try:
        task.single_run_shift_change({
            "dept_id": malicious_dept,
            "shift_type": 1,
            "shift_date": today,
            "shift_classes": 1,
            "time_slot": "08:00-16:00",
        })
    except Exception:
        pass

    assert "%s" in captured["sql"]
    assert malicious_dept in captured["args"]
    assert malicious_dept not in captured["sql"]


def test_public_error_redacts_patient_names_and_ids() -> None:
    """面向前端的错误文案必须脱敏患者姓名/云签 id/长住院号。"""
    from gylapi.api.shift_change.router import _public_error

    # 患者姓名不得回显
    msg = _public_error(Exception("患者 张三, 李四 信息未完善，请完善患者信息后再进行签名！"))
    assert "张三" not in msg and "李四" not in msg
    assert "信息未完善" in msg

    # 云签 user_id / user_name 不得回显
    msg = _public_error(Exception("签名服务器异常 U12345 王医生"))
    assert "U12345" not in msg and "王医生" not in msg

    # 长住院号打码；普通业务文案保留
    msg = _public_error(Exception("该班次已归档无法修改 住院号 12345678"))
    assert "12345678" not in msg
    msg = _public_error(Exception("请选择科室"))
    assert msg == "请选择科室"


def test_public_error_exposes_sign_reason_but_hides_identity() -> None:
    """签名服务返回的业务原因（如"用户暂未登录"）透出给前端，云签 id/姓名继续隐藏。"""
    from gylapi.api.shift_change.router import _public_error

    inner = RuntimeError("签名服务返回错误: code=20002, {'code': 20002, 'data': '用户暂未登录'}")
    msg = _public_error(Exception("签名服务器异常 u0863 杨静1", inner))
    assert "用户暂未登录" in msg
    assert "u0863" not in msg
    assert "杨静1" not in msg

    # 内层不是业务响应（连接/配置类错误）时保持通用文案
    msg = _public_error(Exception("签名服务器异常 U12345 王医生"))
    assert msg == "签名服务器异常，请联系管理员"


def test_update_shift_data_archive_check_uses_full_shift_classes(monkeypatch: pytest.MonkeyPatch) -> None:
    """归档检查必须用完整 '类型-班次' 字符串，不能传前端的裸班次 int。

    前端传 shift_classes=int 1/2/3，库里 scs_shift_info.shift_classes 存 '1-1' 这种格式。
    若参数化传裸 int，MySQL 会把 varchar '1-x' 隐式转成数字 1，误命中其他班次归档记录，
    导致"未归档却报已归档无法编辑"。此用例锁住修复，防止回归。
    """
    from gylapi.api.shift_change import server as scs_server

    class _ArchiveDb(_SignDb):
        def __init__(self, archived_hit: bool = False):
            super().__init__()
            self.archived_hit = archived_hit

        def query_one(self, sql, args=None, **kwargs):
            self.calls.append(("query_one", sql, args))
            if "archived = 1" in sql and self.archived_hit:
                return {"shift_classes": "1-1"}
            return None

    payload = {
        "id": 1,  # 走 UPDATE 分支，避免 INSERT 分支对 patient_info 的强依赖
        "shift_type": 1,
        "shift_classes": 1,  # int，前端实际形态
        "patient_dept_id": 100,
        "shift_date": "2026-12-10",
        "zhenduan": "测试",
    }

    # 未命中：正常写入，且归档检查参数是完整字符串 "1-1" 而非 int 1
    db = _ArchiveDb(archived_hit=False)
    monkeypatch.setattr(scs_server, "db", db)
    scs_server.update_shift_change_data(payload)
    archive_calls = [c for c in db.calls if c[0] == "query_one" and "archived = 1" in c[1]]
    assert len(archive_calls) == 1
    assert archive_calls[0][2] == ("2026-12-10", 100, "1-1")
    assert [c for c in db.calls if c[0] == "execute"]  # 确实写入了

    # 命中归档记录：拒绝写入，且没有 execute
    db2 = _ArchiveDb(archived_hit=True)
    monkeypatch.setattr(scs_server, "db", db2)
    with pytest.raises(Exception, match="该班次已归档无法在修改或新增数据"):
        scs_server.update_shift_change_data(payload)
    assert not [c for c in db2.calls if c[0] == "execute"]


def test_count_and_bed_archive_check_use_full_shift_classes(monkeypatch: pytest.MonkeyPatch) -> None:
    """人数/床位两类归档检查同样必须用完整 '类型-班次' 字符串，口径与患者数据一致。

    update_patient_count 用 "{shift_type}-{shift_classes}"，update_shift_change_bed_data
    固定护士班次用 "2-{shift_classes}"。锁住参数形态，防止改回裸 int 触发 MySQL 隐式转换误判。
    """
    from gylapi.api.shift_change import server as scs_server

    def _archive_args(db_obj):
        return [c[2] for c in db_obj.calls if c[0] == "query_one" and "archived = 1" in c[1]]

    # 人数：shift_type=1、裸班次 int 2 → 完整字符串 "1-2"
    db_count = _SignDb()
    monkeypatch.setattr(scs_server, "db", db_count)
    scs_server.update_patient_count({
        "shift_type": 1,
        "shift_classes": 2,
        "dept_id": 100,
        "shift_date": "2026-12-10",
        "patient_type": "",
        "dept_name": "心内科",
        "count": 5,
    })
    assert _archive_args(db_count) == [("2026-12-10", 100, "1-2")]

    # 床位：固定护士 shift_type=2、裸班次 int 3 → 完整字符串 "2-3"
    db_bed = _SignDb()
    monkeypatch.setattr(scs_server, "db", db_bed)
    scs_server.update_shift_change_bed_data({
        "shift_classes": 3,
        "patient_ward_id": 200,
        "shift_date": "2026-12-10",
        "patient_type": "",
        "patient_ward": "病区",
        "patient_info": "[]",
    })
    assert _archive_args(db_bed) == [("2026-12-10", 200, "2-3")]


def test_scs_route_methods_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """SHIFT_CHANGE 开启时锁定 18 条 scs 路由的方法，防止意外增删/改方法。"""
    app = _app_with_scs(monkeypatch)
    scs = sorted(
        (path, tuple(methods))
        for path, methods in _paths_with_methods(app)
        if path.startswith("/scs/")
    )
    assert len(scs) == 18
    assert ("/scs/refresh_shift_data_status", ("GET",)) in scs
    assert ("/scs/refresh_shift_data", ("POST",)) in scs
    assert ("/scs/sign", ("POST",)) in scs


def _paths_with_methods(app):
    from gylapi.tests.test_contracts import iter_public_routes

    return iter_public_routes(app)


def _mock_single_run_env(monkeypatch: pytest.MonkeyPatch, *, acquire_result: bool = True):
    """为 single_run_shift_change 搭建隔离环境，捕获锁调用。"""
    from gylapi.api.shift_change import task

    calls: dict = {"acquire": [], "release": [], "doctor": 0}

    class _Db:
        def query_one(self, sql, args=None):
            return None

        def query_all(self, sql, args=None):
            return [{"sid": 1}]

    class _RedisClient:
        def exists(self, key):
            return False

    monkeypatch.setattr(task, "db", _Db())
    monkeypatch.setattr(task, "is_in_transition_period", lambda: False)
    monkeypatch.setattr(
        task, "get_complete_time_slot",
        lambda slot: ("2020-01-01 08:00:00", "2020-01-01 16:00:00"),
    )
    monkeypatch.setattr(task, "query_shift_config", lambda dept_id=None: None)
    monkeypatch.setattr(task.redis, "Redis", lambda **kw: _RedisClient())

    def _acquire(client, key, token, ttl):
        calls["acquire"].append((key, token, ttl))
        return acquire_result

    def _release(client, key, token):
        calls["release"].append((key, token))
        return True

    monkeypatch.setattr(task, "acquire_lock", _acquire)
    monkeypatch.setattr(task, "release_lock", _release)

    def _doctor(*a, **k):
        calls["doctor"] += 1

    monkeypatch.setattr(task, "doctor_shift_change", _doctor)
    return calls


def _today_payload(**overrides):
    payload = {
        "dept_id": 100,
        "shift_type": 1,
        "shift_date": datetime.now().strftime("%Y-%m-%d"),
        "shift_classes": 1,
        "time_slot": "08:00-16:00",
    }
    payload.update(overrides)
    return payload


def test_refresh_cooldown_rejects_duplicate_and_key_has_shift_dimension(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同科室同班次抢锁失败时必须拒绝，且锁 key 含科室/日期/类型-班次类别。"""
    from gylapi.api.shift_change import task

    calls = _mock_single_run_env(monkeypatch, acquire_result=False)
    with pytest.raises(Exception, match="请先歇一歇"):
        task.single_run_shift_change(_today_payload())

    assert calls["doctor"] == 0, "抢锁失败不应执行刷新"
    key = calls["acquire"][0][0]
    for part in ("100", datetime.now().strftime("%Y-%m-%d"), "1-1"):
        assert part in key
    assert "08:00-16:00" not in key, "time_slot 是班次描述，不应进 key"
    assert calls["acquire"][0][2] == 300, "冷却秒数应取配置默认值"


def test_refresh_cooldown_keeps_lock_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """刷新成功后保留锁到 TTL 过期，形成冷却（不立即释放）。"""
    from gylapi.api.shift_change import task

    calls = _mock_single_run_env(monkeypatch, acquire_result=True)
    task.single_run_shift_change(_today_payload())

    assert calls["doctor"] == 1
    assert calls["release"] == [], "成功不应立即释放锁"


def test_refresh_cooldown_releases_lock_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """刷新失败时立即释放锁，允许修正后重试。"""
    from gylapi.api.shift_change import task

    calls = _mock_single_run_env(monkeypatch, acquire_result=True)

    def _boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(task, "doctor_shift_change", _boom)
    with pytest.raises(RuntimeError, match="boom"):
        task.single_run_shift_change(_today_payload())

    assert len(calls["release"]) == 1, "失败应立即释放锁"


def test_refresh_cooldown_key_differs_by_type_and_classes(monkeypatch: pytest.MonkeyPatch) -> None:
    """医生/护理、早/中/晚班组合不同即产生不同 key；time_slot 不影响 key。"""
    from gylapi.api.shift_change import task

    base = _today_payload()
    key = task.refresh_cooldown_key(base)
    assert key == task.refresh_cooldown_key(_today_payload(time_slot="08:00-16:30")), (
        "同一班次仅 time_slot 不同，应共用冷却锁"
    )
    assert key != task.refresh_cooldown_key(_today_payload(shift_classes=2))
    assert key != task.refresh_cooldown_key(_today_payload(shift_type=2))
    assert key != task.refresh_cooldown_key(_today_payload(dept_id=101))
    assert key != task.refresh_cooldown_key(_today_payload(shift_date="2026-12-03"))


def test_single_run_reuses_cooldown_lock_from_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    """异步 worker 透传已抢到的锁时，不再二次抢锁，也不自行释放。"""
    from gylapi.api.shift_change import task

    # acquire_result=False 模拟锁已被他人持有：正常路径会拒绝；
    # 但透传 cooldown_lock 后应跳过 acquire，直接执行业务。
    calls = _mock_single_run_env(monkeypatch, acquire_result=False)
    task.single_run_shift_change(
        _today_payload(),
        cooldown_lock=("shift_change:refresh:from:queue", "token-123"),
    )

    assert calls["acquire"] == [], "已抢锁不应二次 acquire"
    assert calls["release"] == [], "锁生命周期由 worker 负责，函数内不释放"
    assert calls["doctor"] == 1


def test_doctor_title_cron_calls_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """医生职称 cron 入口复用 server.fetch_doctor_title，成功退出码 0。"""
    from gylapi.api.shift_change import doctor_title_task
    from gylapi.core.config import reload_settings

    monkeypatch.setenv("GYL_HIS_PG_ENABLED", "true")
    monkeypatch.setenv("GYL_REDIS_ENABLED", "true")
    reload_settings()
    monkeypatch.setattr(doctor_title_task, "configure_logging", lambda: None)

    calls = []
    monkeypatch.setattr(doctor_title_task, "fetch_doctor_title", lambda: calls.append(1))

    assert doctor_title_task.main() == 0
    assert calls == [1]


def test_doctor_title_cron_fails_when_dependencies_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """HIS PG / Redis 未启用时 cron 明确失败，不静默跳过。"""
    from gylapi.api.shift_change import doctor_title_task
    from gylapi.core.config import reload_settings

    monkeypatch.setenv("GYL_HIS_PG_ENABLED", "false")
    monkeypatch.setenv("GYL_REDIS_ENABLED", "false")
    reload_settings()
    monkeypatch.setattr(doctor_title_task, "configure_logging", lambda: None)

    assert doctor_title_task.main() == 1


def test_doctor_title_cron_registered_in_crontab() -> None:
    """防止迁移时再次漏掉医生职称定时入口。"""
    from pathlib import Path

    crontab = Path(__file__).resolve().parents[2] / "deploy" / "crontab.example"
    text = crontab.read_text(encoding="utf-8")

    assert "15 0,12,20 * * *" in text
    assert "gylapi.api.shift_change.doctor_title_task" in text
