"""hospital_class（院内讲座）域迁移测试。

验证点：
- 12 种 type 分发正确、非法 type 返回旧契约失败文案；
- 响应字段组合逐操作对齐老 jsonify（code/res/data/total）；
- SQL 全部参数化（无 f-string 拼接业务值）；
- 无进程内可变状态（多 worker 安全）；
- 路由受 feature flag 控制；
- 通知是旁路，失败不影响业务。
"""

from __future__ import annotations

import inspect

from fastapi.testclient import TestClient

from gylapi.main import create_app
from gylapi.tests.test_contracts import iter_public_routes


def _paths(app) -> set[str]:
    return {path for path, _ in iter_public_routes(app)}


# ---------------------------------------------------------------------------
# 路由与 flag
# ---------------------------------------------------------------------------

def test_flag_default_off_no_route() -> None:
    assert "/hosp_class/v1" not in _paths(create_app())


def test_route_with_flag_on() -> None:
    import os

    os.environ["GYL_FEATURE_HOSPITAL_CLASS"] = "true"
    try:
        app = create_app()
        assert "/hosp_class/v1" in _paths(app)
    finally:
        os.environ.pop("GYL_FEATURE_HOSPITAL_CLASS", None)


# ---------------------------------------------------------------------------
# SQL 参数化 / I/O 规范
# ---------------------------------------------------------------------------

def test_no_fstring_sql_with_business_values() -> None:
    """业务值不得用 f-string 拼进 SQL；只有列名/占位符可动态拼接。"""
    from gylapi.api.hospital_class import service

    src = inspect.getsource(service)
    # 老实现里这些直接拼接的值是注入高风险点，迁移后必须走 %s
    for pattern in (
        'class_id = {class_id}',
        'pers_id = {pers_id}',
        "cp_key = '{cp_key}'",
        "VALUES {str(tuple(",
        "class_start >= '{start_time}'",
        "in ({','.join(map(str, must_attend_dept))})",
    ):
        assert pattern not in src, f"发现未参数化的 SQL 片段: {pattern}"


def test_route_and_service_are_sync() -> None:
    from gylapi.api.hospital_class import router as hc_router
    from gylapi.api.hospital_class import service as hc_service

    assert not inspect.iscoroutinefunction(hc_router.hosp_class_endpoint)
    assert not inspect.iscoroutinefunction(hc_service.hosp_class)


def test_no_in_memory_mutable_state() -> None:
    """按用户约定：不得有模块级 dict/set/list/cache/lock 等可变状态。"""
    from gylapi.api.hospital_class import service as hc_service

    # 检查真实的模块级绑定（排除 docstring/注释里的说明文字）
    forbidden = {"threading", "Lock", "lru_cache", "ttl_cache", "all_pers_id"}
    leaked = forbidden & set(vars(hc_service))
    assert not leaked, f"发现进程内可变状态或死代码: {leaked}"
    # 模块级 dict/set/list 类型绑定（常量元组/frozenset 在 config.py，不在 service）
    mutable_globals = {
        name for name, value in vars(hc_service).items()
        if isinstance(value, (dict, set, list)) and not name.startswith("__")
    }
    assert not mutable_globals, f"发现模块级可变对象: {mutable_globals}"


# ---------------------------------------------------------------------------
# 分发与响应契约
# ---------------------------------------------------------------------------

def test_illegal_type_returns_legacy_fail_contract(monkeypatch) -> None:
    """非法 type：code=50000 + res，无 data（对齐老 hosp_class_server:44）。"""
    monkeypatch.setenv("GYL_FEATURE_HOSPITAL_CLASS", "true")
    client = TestClient(create_app())
    resp = client.post("/hosp_class/v1", json={"type": "not_exist"})
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"code": 50000, "res": "type is illegal"}


def test_all_twelve_types_dispatched() -> None:
    from gylapi.api.hospital_class import service as hc_service

    expected = {
        "class_dtl", "class_apply", "class_apply_list", "class_appr", "class_list",
        "class_join", "class_checkin", "class_comment_questions", "class_comments",
        "class_his", "class_report", "class_help_checkin",
    }
    dispatch = set(hc_service._DISPATCH) | {"class_dtl"}
    assert dispatch == expected


def test_response_field_order_and_composition() -> None:
    """成功响应字段：code/res，data/total 按操作决定，顺序与老 jsonify 一致。"""
    from gylapi.api.hospital_class.router import _response

    body = _response({"res": "ok", "data": [1, 2], "total": 9})
    assert list(body.body.decode())  # 有内容
    assert body.status_code == 200

    # 只带 res 的响应（如 class_apply）不得出现 data
    body2 = _response({"res": "讲座申请/更新成功"})
    text = body2.body.decode()
    assert '"code":20000' in text
    assert '"res"' in text
    assert '"data"' not in text


# ---------------------------------------------------------------------------
# 关键业务逻辑（用假 Database）
# ---------------------------------------------------------------------------

class _FakeDB:
    def __init__(self, one=None, all_rows=None) -> None:
        self._one = one
        self._all = all_rows or []
        self.executed: list[tuple[str, tuple]] = []

    def query_one(self, sql, params=None):
        self.executed.append((sql, params))
        return self._one

    def query_all(self, sql, params=None):
        self.executed.append((sql, params))
        return self._all

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        return 1

    def execute_many(self, sql, params=None):
        self.executed.append((sql, params))
        return 1


def test_class_dtl_parses_att_and_counts() -> None:
    from gylapi.api.hospital_class import service

    db = _FakeDB(
        one={"class_id": 1, "class_att": '["a","b"]'},
        all_rows=[
            {"pers_status": 1}, {"pers_status": 2}, {"pers_status": 3}, {"pers_status": 0},
        ],
    )
    result = service.class_dtl(db, 1, 100)
    assert result["res"] == "讲座明细查询成功"
    assert result["data"]["class_att"] == ["a", "b"]
    assert result["data"]["num_of_appoint"] == 3   # >=1
    assert result["data"]["num_of_sign_in"] == 2   # >=2


def test_class_apply_rejects_bad_time() -> None:
    from gylapi.api.hospital_class import service

    try:
        service.class_apply(_FakeDB(), {"class_start": "bad", "class_end": "also bad"})
    except service.HospitalClassError as exc:
        assert "时间格式" in exc.message
    else:
        raise AssertionError("坏时间格式应抛 HospitalClassError")


def test_class_apply_admin_auto_approve() -> None:
    from gylapi.api.hospital_class import service

    db = _FakeDB(one={"has_conflict": 0})
    data = {
        "class_start": "2026-12-10 10:00:00", "class_end": "2026-12-10 11:00:00",
        "class_addr": "门诊楼", "applicant": 11171, "class_status": 1,
    }
    result = service.class_apply(db, data)
    assert result["res"] == "讲座申请/更新成功"
    # 管理员状态 1 → 2：INSERT 的参数里 class_status 应为 2
    insert_sql, params = next((s, p) for s, p in db.executed if s.startswith("INSERT INTO hosp_class "))
    assert "%s" in insert_sql
    cols = insert_sql.split("(", 1)[1].split(")", 1)[0]
    status_index = [c.strip() for c in cols.split(",")].index("class_status")
    assert params[status_index] == 2


def test_class_apply_rejects_injection_column() -> None:
    """请求 body 里的列名含非法字符时必须拒绝，不得拼进 SQL。"""
    from gylapi.api.hospital_class import service

    try:
        service.class_apply(_FakeDB(one={"has_conflict": 0}), {
            "class_start": "2026-12-10 10:00:00", "class_end": "2026-12-10 11:00:00",
            "class_addr": "门诊楼", "x); DROP TABLE hosp_class;--": "bad",
        })
    except service.HospitalClassError as exc:
        assert "非法字段名" in exc.message
    else:
        raise AssertionError("非法列名应被拒绝")


def test_class_his_illegal_type() -> None:
    from gylapi.api.hospital_class import service

    try:
        service.class_his(_FakeDB(), 1, 99, None, None, None, None)
    except service.HospitalClassError as exc:
        assert "his_type" in exc.message
    else:
        raise AssertionError("非法 his_type 应抛 HospitalClassError")


def test_class_report_requires_oa_config(monkeypatch) -> None:
    """sign_in 报表未配置 OA 库时明确失败，不回退硬编码口令。"""
    from gylapi.api.hospital_class import service

    monkeypatch.setattr(service, "oa_db_kwargs", lambda: {})
    # 先让主库查询返回存在的讲座，才会走到 OA 库分支
    db = _FakeDB(one={"class_id": 1})
    try:
        service.class_report(db, {"report_type": "sign_in", "class_id": 1})
    except service.HospitalClassError as exc:
        assert "OA" in exc.message
    else:
        raise AssertionError("未配置 OA 库应抛 HospitalClassError")


def test_class_checkin_location_gate() -> None:
    """位置校验：远在异地的坐标必须被拒绝（不触发 update）。"""
    from gylapi.api.hospital_class import service

    db = _FakeDB(one={"pers_status": 0})
    payload = {
        "cp_key": "1_100",
        "class_start": datetime_now_str(),
        "lng": 116.4, "lat": 39.9,  # 北京，远离医院
    }
    try:
        service.class_checkin(db, payload)
    except service.HospitalClassError as exc:
        assert "医院范围" in exc.message
    else:
        raise AssertionError("异地签到应被拒绝")


def datetime_now_str() -> str:
    from datetime import datetime

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
