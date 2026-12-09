"""pre_hospital_system（院前急救）域迁移测试。

验证点：
- 9 条路由受 feature flag 控制，POST/GET 方法与老蓝图一致；
- 响应契约为 compact（成功 code/data，失败 code/res，HTTP 200），
  缺参文案保留老 validate_params 形态；
- SQL 全参数化（业务值不进 f-string），body 列名正则校验；
- 统计基于分页前全量数据，与老实现口径一致；
- 无进程内可变状态（多 worker 安全），服务与路由均为同步函数。
"""

from __future__ import annotations

import inspect
import json

import pytest
from fastapi.testclient import TestClient

from gylapi.main import create_app
from gylapi.tests.test_contracts import iter_public_routes

PATHS = (
    "/phs/register",
    "/phs/delete_register",
    "/phs/update_patient_info",
    "/phs/query_patient_info",
    "/phs/query_patient_list",
    "/phs/query_record_list",
    "/phs/query_patient_record_list",
    "/phs/create_patient_record",
    "/phs/car_no_list",
)


class _FakeDB:
    def __init__(self, one=None, all_rows=None) -> None:
        self.one = one
        self.all_rows = list(all_rows or [])
        self.executed: list[tuple[str, str, object]] = []
        self.many: list[tuple[str, object]] = []

    def query_one(self, sql, params=None):
        self.executed.append(("query_one", sql, params))
        return self.one

    def query_all(self, sql, params=None):
        self.executed.append(("query_all", sql, params))
        return list(self.all_rows)

    def execute(self, sql, params=None):
        self.executed.append(("execute", sql, params))
        return 1

    def execute_many(self, sql, params=None):
        self.many.append((sql, params))
        return len(params or [])


# ---------------------------------------------------------------------------
# 路由与 flag
# ---------------------------------------------------------------------------

def _paths(app) -> set[str]:
    return {path for path, _ in iter_public_routes(app)}


def test_flag_default_off_no_route() -> None:
    paths = _paths(create_app())
    assert not any(path in paths for path in PATHS)


def test_route_with_flag_on_and_methods() -> None:
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("GYL_FEATURE_PRE_HOSPITAL_SYSTEM", "true")
    try:
        app = create_app()
        actual = dict(iter_public_routes(app))
        for path in PATHS:
            assert path in actual, path
        assert actual["/phs/register"] == ["POST"]
        assert actual["/phs/delete_register"] == ["POST"]
        assert actual["/phs/update_patient_info"] == ["POST"]
        for path in PATHS[3:]:
            assert actual[path] == ["GET", "POST"], path
    finally:
        monkeypatch.undo()


# ---------------------------------------------------------------------------
# 响应契约
# ---------------------------------------------------------------------------

def test_success_contract_compact(monkeypatch) -> None:
    from gylapi.api.pre_hospital_system import router as phs_router

    monkeypatch.setenv("GYL_FEATURE_PRE_HOSPITAL_SYSTEM", "true")
    monkeypatch.setattr(phs_router, "db", _FakeDB(all_rows=[{"id": 1}]))
    resp = TestClient(create_app()).post("/phs/query_record_list", json={})
    assert resp.status_code == 200
    assert resp.json() == {"code": 20000, "data": [{"id": 1}]}


def test_missing_param_message_keeps_legacy_quotes(monkeypatch) -> None:
    monkeypatch.setenv("GYL_FEATURE_PRE_HOSPITAL_SYSTEM", "true")
    resp = TestClient(create_app()).post("/phs/query_patient_list", json={"start_date": "2026-01-01"})
    assert resp.status_code == 200
    assert resp.json() == {
        "code": 50000,
        "res": "Missing parameter: 'Missing params: end_date'",
    }


def test_business_error_contract_no_data(monkeypatch) -> None:
    from gylapi.api.pre_hospital_system import router as phs_router

    monkeypatch.setenv("GYL_FEATURE_PRE_HOSPITAL_SYSTEM", "true")
    monkeypatch.setattr(phs_router, "db", _FakeDB())
    resp = TestClient(create_app()).post("/phs/register", json={"operater": "陌生人"})
    assert resp.status_code == 200
    assert resp.json() == {
        "code": 50000,
        "res": "操作用户不存在! 急救登记仅允许调度人员操作",
    }


def test_none_result_becomes_empty_dict() -> None:
    from gylapi.api.pre_hospital_system.router import _respond

    assert json.loads(_respond(lambda: None).body) == {"code": 20000, "data": {}}


# ---------------------------------------------------------------------------
# SQL 参数化 / 多 worker 安全
# ---------------------------------------------------------------------------

def test_no_fstring_sql_with_business_values() -> None:
    from gylapi.api.pre_hospital_system import service

    src = inspect.getsource(service)
    for pattern in (
        "register_id = {register_id}",
        "record_id = {record_id}",
        "patient_name = '{",
        "xindiantu = '{",
        "a.create_at BETWEEN '{",
        "LIKE '%{",
    ):
        assert pattern not in src, f"发现未参数化的 SQL 片段: {pattern}"


def test_column_name_validation() -> None:
    from gylapi.api.pre_hospital_system.service import PreHospitalError, _safe_columns

    assert _safe_columns(["patient_name", "create_at"]) == ("patient_name", "create_at")
    with pytest.raises(PreHospitalError):
        _safe_columns(["patient_name); DROP TABLE x --"])


def test_no_in_memory_mutable_state() -> None:
    from gylapi.api.pre_hospital_system import service as phs_service
    from gylapi.api.pre_hospital_system import config as phs_config

    forbidden = {"threading", "Lock", "lru_cache", "ttl_cache"}
    assert not (forbidden & set(vars(phs_service)))
    for module in (phs_service, phs_config):
        mutable = {
            name for name, value in vars(module).items()
            if isinstance(value, (dict, set, list)) and not name.startswith("__")
        }
        assert not mutable, f"{module.__name__} 发现模块级可变对象: {mutable}"


def test_route_and_service_are_sync() -> None:
    from gylapi.api.pre_hospital_system import router as phs_router
    from gylapi.api.pre_hospital_system import service as phs_service

    assert not inspect.iscoroutinefunction(phs_service.patient_registration)
    assert not inspect.iscoroutinefunction(phs_router.patient_register)


# ---------------------------------------------------------------------------
# 业务逻辑
# ---------------------------------------------------------------------------

def test_registration_operator_and_datetime_cleaning() -> None:
    from gylapi.api.pre_hospital_system import service as phs_service

    db = _FakeDB()
    payload = {
        "operater": "屈元韦", "operater_id": "9", "patient_name": "测试",
        "laidiansj": "NaN", "paichesj": "",
    }
    original = dict(payload)
    phs_service.patient_registration(db, payload)
    assert payload == original  # 不修改调用方入参，清洗只在副本上进行
    kind, sql, params = db.executed[0]
    assert kind == "execute"
    assert "INSERT INTO nsyy_gyl.phs_patient_registration" in sql
    assert "laidiansj" not in sql and "paichesj" not in sql
    assert "测试" in params
    assert "create_at" in sql


def test_query_patient_list_statistics_use_full_data() -> None:
    from gylapi.api.pre_hospital_system import service as phs_service

    rows = [
        {"xindianjianhu": 1, "yisheng": "连明明, 王朋", "sandazx": "胸痛", "bingli1": 0, "bingli2": 0},
        {"xindiantuz": "已做", "hushi": "朱澳", "sandazx": "卒中", "bingli1": 0, "bingli2": 0},
        {"xindiantuz": "未做", "siji": "王龙", "bingli1": 0, "bingli2": 0},
    ]
    result = phs_service.query_patient_list(_FakeDB(all_rows=rows), None, "2026-01-01", "2026-01-31", 1, 1)
    stats = result["statistical_data"]
    assert result["total"] == 3
    assert len(result["list"]) == 1
    assert stats["心电监护"] == 1
    assert stats["已做心电图"] == 1
    assert stats["胸痛中心"] == 1
    assert stats["卒中中心"] == 1
    assert stats["医生工作量"]["连明明"] == 1
    assert stats["医生工作量"]["王朋"] == 1
    assert stats["护士工作量"]["朱澳"] == 1
    assert stats["司机工作量"]["王龙"] == 1
    assert stats["静脉通道-建立"] == 0


def test_patient_info_uses_parameters() -> None:
    from gylapi.api.pre_hospital_system import service as phs_service

    db = _FakeDB()
    phs_service.query_patient_info(db, "12", "2")
    _, sql, params = db.executed[0]
    assert "register_id = %s" in sql and "record_id = %s" in sql
    assert params == (12, 2)


def test_create_patient_record_derives_fields_with_params() -> None:
    from gylapi.api.pre_hospital_system import service as phs_service

    db = _FakeDB(one={"register_id": 7, "daoyuansj": None})
    phs_service.create_patient_record(db, 7, 2, [
        {"field_name": "patient_name", "field_value": "张三", "field_type": "text"},
        {"field_name": "temperature", "field_value": "36.5", "field_type": "text"},
        {"field_name": "condition", "field_value": "III级", "field_type": "text"},
        {"field_name": "treatments", "field_value": "心电图,心电监护,颈椎固定,6.1", "field_type": "text"},
    ])
    updates = [call for call in db.executed if call[0] == "execute"]
    assert any("UPDATE nsyy_gyl.phs_patient_registration SET" in call[1] for call in updates)
    assert any("bingqing_level = %s" in call[1] and 3 in call[2] for call in updates)
    assert any("xindiantu = %s" in call[1] for call in updates)
    assert any("jingzhui = %s" in call[1] for call in updates)
    assert any("xindianjianhu = %s" in call[1] for call in updates)
    assert any("xuetang = %s" in call[1] for call in updates)
    assert db.many and "%s, %s, %s, %s, %s" in db.many[0][0]
    assert db.many[0][1][0] == (7, 2, "patient_name", "张三", "text")


def test_create_patient_record_missing_patient() -> None:
    from gylapi.api.pre_hospital_system.service import PreHospitalError, create_patient_record

    with pytest.raises(PreHospitalError, match="未找到该患者的登记信息"):
        create_patient_record(_FakeDB(one=None), 7, 2, [])


def test_car_no_list_immutable() -> None:
    from gylapi.api.pre_hospital_system import config as phs_config
    from gylapi.api.pre_hospital_system import service as phs_service

    assert isinstance(phs_config.CAR_NO_LIST, tuple)
    assert tuple(phs_service.car_no_list()) == phs_config.CAR_NO_LIST
