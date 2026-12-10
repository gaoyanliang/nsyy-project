"""康复排班域测试：规则算法、区间幂等回填、旧契约、DB 规范、编辑联动。"""

from __future__ import annotations

import inspect
import re
from contextlib import contextmanager

import pytest
from datetime import date

from fastapi.testclient import TestClient

from gylapi.main import create_app
from gylapi.tests.test_contracts import iter_public_routes

D1 = "12496"  # 康复治疗一部
D2 = "12497"  # 康复治疗二部


def _paths(app) -> set[str]:
    return {path for path, _ in iter_public_routes(app)}


def _people():
    from gylapi.api.rehab.service import Staff

    # 规则测试关闭年假，避免行政班被年假替换；年假单独用带天数的档案验证。
    return (
        tuple(Staff(i, D1, f"治疗师{i}", "therapist", date(2025, 1, 1),
                    annual_leave_days=0) for i in range(1, 5))
        + (Staff(11, D1, "评估师11", "assessor", date(2025, 1, 1), annual_leave_days=0),)
        + (Staff(12, D1, "评估师12", "assessor", date(2025, 1, 1), annual_leave_days=0),)
    )


def _generate(start, end, *, people=None):
    from gylapi.api.rehab import calendar_data
    from gylapi.api.rehab.service import generate_schedule

    years = tuple(range(start.year, end.year + 1))
    return generate_schedule(
        people if people is not None else _people(),
        start,
        end,
        calendar_data.holiday_map(years),
        calendar_data.makeup_set(years),
    )


# ---------------------------------------------------------------------------
# flag / 契约 / 规范
# ---------------------------------------------------------------------------

def test_flag_default_off_no_rehab_routes() -> None:
    paths = _paths(create_app())
    assert not any(path.startswith("/rehab/") for path in paths)


def test_routes_registered_when_flag_on(monkeypatch) -> None:
    monkeypatch.setenv("GYL_FEATURE_REHAB", "true")
    paths = _paths(create_app())
    assert "/rehab/staff" in paths
    assert "/rehab/schedule/week" in paths
    assert "/rehab/schedule/cell" in paths
    assert "/rehab/history/backfill" in paths


def test_routes_are_sync() -> None:
    from gylapi.api.rehab import router as rehab_router
    from gylapi.api.rehab import service as rehab_service

    for name in ("list_staff", "import_staff", "update_staff", "delete_staff",
                 "week_board", "edit_cell", "generate", "backfill", "list_schedule"):
        assert not inspect.iscoroutinefunction(getattr(rehab_router, name)), name
    assert not inspect.iscoroutinefunction(rehab_service.generate_schedule)


def test_no_module_level_mutable_state() -> None:
    from gylapi.api.rehab import calendar_data, config, importer, router, service, store

    for module in (config, calendar_data, service, store, importer, router):
        mutable = {
            name for name, value in vars(module).items()
            if isinstance(value, (dict, set, list)) and not name.startswith("__")
        }
        assert not mutable, f"{module.__name__}: {mutable}"
        assert not {"lru_cache", "threading", "Lock"} & set(vars(module))


def test_sql_has_no_business_value_fstring() -> None:
    from gylapi.api.rehab import store

    src = inspect.getsource(store)
    sql_lines = [
        line for line in src.splitlines()
        if re.search(r'\b(SELECT|INSERT|UPDATE|DELETE)\b', line)
    ]
    sql_src = "\n".join(sql_lines)
    for pattern in (
        r'f".*\{start_date\}', r'f".*\{end_date\}',
        r'f".*\{staff_id\}', r'f".*\{dept_code\}',
    ):
        assert not re.search(pattern, sql_src), pattern


def test_failed_contract_has_no_data(monkeypatch) -> None:
    monkeypatch.setenv("GYL_FEATURE_REHAB", "true")
    client = TestClient(create_app())
    resp = client.get("/rehab/calendar", params={"start_date": "bad"})
    assert resp.status_code == 200
    assert resp.json() == {"code": 50000, "res": "start_date 日期格式错误，应为 YYYY-MM-DD"}


def test_rehab_board_served_from_same_origin() -> None:
    from fastapi import FastAPI
    from gylapi.health import router

    app = FastAPI()
    app.include_router(router)
    resp = TestClient(app).get("/rehab-board")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "/rehab/schedule" in resp.text


# ---------------------------------------------------------------------------
# 排班规则
# ---------------------------------------------------------------------------

def test_schedule_dates_are_iso_not_rfc822(monkeypatch) -> None:
    from gylapi.api.rehab import router as rehab_router

    class _Fake:
        def query_all(self, sql, params=None):
            return [{
                "cal_date": date(2025, 1, 1), "slot": "AM", "dept_code": D1,
                "staff_id": 1, "role": "therapist", "slot_type": "duty",
                "season": "winter", "time_range": "08:00-11:30", "holiday_name": "元旦",
                "credit_key": "", "source": "generated", "his_account": "0392",
            }]

    monkeypatch.setattr(rehab_router, "db", _Fake())
    monkeypatch.setenv("GYL_FEATURE_REHAB", "true")
    client = TestClient(create_app())
    body = client.get("/rehab/schedule", params={
        "start_date": "2025-01-01", "end_date": "2025-01-01"
    }).json()
    assert body["code"] == 20000
    assert body["data"]["rows"][0]["cal_date"] == "2025-01-01"


def test_calendar_only_stores_exceptions() -> None:
    result = _generate(date(2025, 1, 1), date(2025, 1, 31))
    rows = result["calendar_rows"]
    assert rows and all(r["day_type"] in ("holiday", "makeup_workday") for r in rows)
    assert all("batch_id" not in r and "season" not in r for r in rows)
    assert {r["cal_date"] for r in rows} >= {"2025-01-01", "2025-01-26"}


def test_season_time_ranges_are_fixed_months() -> None:
    from gylapi.api.rehab.service import season_of, time_range_of

    assert season_of(date(2025, 5, 1)) == "summer"
    assert season_of(date(2025, 10, 31)) == "summer"
    assert season_of(date(2025, 11, 1)) == "winter"
    assert season_of(date(2026, 4, 30)) == "winter"
    assert time_range_of(date(2025, 5, 1), "AM") == "08:30-12:00"
    assert time_range_of(date(2026, 1, 1), "PM") == "14:00-17:30"


def test_normal_week_has_five_and_half_admin_days() -> None:
    result = _generate(date(2025, 1, 6), date(2025, 1, 11))
    for person in _people():
        admin = [r for r in result["schedule_rows"]
                 if r.staff_id == person.staff_id and r.slot_type == "admin"]
        assert len(admin) == 11, person.staff_name
    duty = [r for r in result["schedule_rows"] if r.slot_type == "duty"]
    assert duty and all(r.slot == "PM" and r.role == "therapist" for r in duty)


def test_holiday_and_weekend_duty_rules() -> None:
    rows = _generate(date(2025, 1, 1), date(2025, 1, 12))["schedule_rows"]
    holiday = [r for r in rows if r.cal_date == date(2025, 1, 1)]
    assert len([r for r in holiday if r.role == "therapist" and r.slot_type == "duty"]) == 4
    assert len([r for r in holiday if r.role == "assessor" and r.slot_type == "duty"]) == 2
    sunday = [r for r in rows if r.cal_date == date(2025, 1, 5)]
    assert len([r for r in sunday if r.slot_type == "duty"]) == 4
    assert not [r for r in sunday if r.role == "assessor"]
    saturday = [r for r in rows if r.cal_date == date(2025, 1, 11)]
    assert len([r for r in saturday if r.slot_type == "duty"]) == 2
    assert all(r.slot == "PM" for r in saturday if r.slot_type == "duty")


def test_makeup_workday_overrides_weekend() -> None:
    rows = _generate(date(2026, 1, 4), date(2026, 1, 4))["schedule_rows"]
    assert all(r.slot_type == "admin" for r in rows)
    assert len(rows) == 12
    assert not [r for r in rows if r.slot_type == "duty"]


def test_comp_credit_valid_next_week_and_consumed() -> None:
    result = _generate(date(2025, 1, 1), date(2025, 1, 12))
    rows = result["schedule_rows"]
    credits = [c for c in result["credit_rows"] if c.source_date == date(2025, 1, 1)]
    assert credits
    for credit in credits:
        assert credit.earned_half_days == 2
        assert credit.valid_from == date(2025, 1, 2)   # 值班次日起 1 个自然月
        assert credit.valid_until == date(2025, 2, 1)
        taken = [r for r in rows if r.credit_key == credit.credit_key]
        assert len(taken) == 2
        assert all(r.slot_type == "comp_leave" for r in taken)


def test_manual_credit_planning() -> None:
    from gylapi.api.rehab.service import plan_credit_consumption

    plan = plan_credit_consumption(
        [(date(2025, 1, 6), "AM"), (date(2025, 1, 6), "PM"), (date(2025, 1, 7), "AM")], 3
    )
    assert plan == (
        (date(2025, 1, 6), "AM"), (date(2025, 1, 6), "PM"), (date(2025, 1, 7), "AM")
    )
    assert plan_credit_consumption([], 2) == ()


def test_hire_date_filters_old_rows() -> None:
    from gylapi.api.rehab.service import Staff

    people = _people() + (Staff(99, D1, "新入职", "therapist", date(2025, 1, 8)),)
    rows = [r for r in _generate(date(2025, 1, 6), date(2025, 1, 12), people=people)["schedule_rows"]
            if r.staff_id == 99]
    assert rows and min(r.cal_date for r in rows) == date(2025, 1, 8)


def test_generation_is_deterministic() -> None:
    first = _generate(date(2025, 2, 1), date(2025, 3, 31))
    second = _generate(date(2025, 2, 1), date(2025, 3, 31))
    assert first["schedule_rows"] == second["schedule_rows"]
    assert first["credit_rows"] == second["credit_rows"]


def test_dual_role_person_is_scheduled_once() -> None:
    from gylapi.api.rehab.service import Staff

    people = _people() + (
        Staff(31, D1, "张舒", "therapist", date(2025, 1, 1)),
        Staff(41, D1, "张舒", "assessor", date(2025, 1, 1)),
    )
    result = _generate(date(2025, 1, 1), date(2025, 1, 11), people=people)
    admin = [r for r in result["schedule_rows"]
             if r.staff_id in (31, 41) and r.slot_type == "admin"]
    assert len({(r.cal_date, r.slot) for r in admin}) == len(admin)
    holiday = [r for r in result["schedule_rows"]
               if r.cal_date == date(2025, 1, 1) and r.staff_id in (31, 41)]
    assert len({r.slot for r in holiday}) == len(holiday)


def test_department_isolation() -> None:
    from gylapi.api.rehab.service import Staff

    people = _people() + (Staff(21, D2, "二部治疗师", "therapist", date(2025, 1, 1)),)
    result = _generate(date(2025, 1, 6), date(2025, 1, 11), people=people)
    assert all(r.dept_code == D2 for r in result["schedule_rows"] if r.staff_id == 21)
    assert not [r for r in result["schedule_rows"] if r.staff_id == 21 and r.dept_code == D1]


# ---------------------------------------------------------------------------
# 名单归一化 / 回填入口
# ---------------------------------------------------------------------------

def test_importer_aliases_and_his_account() -> None:
    from gylapi.api.rehab.importer import normalize_staff_rows

    rows = normalize_staff_rows([
        {"科室": "康复治疗一部", "姓名": "张三", "岗位": "治疗师",
         "入职日期": "2024-03-01", "his账号": "0392"},
        {"dept": "二部", "name": "李四", "role": "评估师",
         "hire_date": "2025-06-15", "his_account": "959"},
    ])
    assert rows[0]["dept_code"] == D1
    assert rows[0]["his_account"] == "0392"
    assert rows[1]["dept_code"] == D2
    assert rows[1]["his_account"] == "0959"  # 数值形式补零保留前导 0


class _FakeCursor:
    def __init__(self, calls: list[tuple[str, object]]) -> None:
        self.calls = calls

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        return 1

    def executemany(self, sql, params=None):
        self.calls.append((sql, params))
        return len(params or ())

    def fetchall(self):
        return []


class _FakeDB:
    def __init__(self, staff_rows=None, admin_row=None) -> None:
        self.staff_rows = staff_rows if staff_rows is not None else []
        self.admin_row = ({"admin_id": 1, "admin_name": "刘春敏", "is_super": 1}
                          if admin_row is None else admin_row)
        self.calls: list[tuple[str, object]] = []

    def query_all(self, sql, params=None):
        self.calls.append((sql, params))
        if "FROM rehab_staff" in sql:
            return self.staff_rows
        return []

    def query_one(self, sql, params=None):
        self.calls.append((sql, params))
        if "FROM rehab_admin" in sql:
            name = params[0] if params else None
            admin = self.admin_row
            if not admin or admin.get("admin_name") != name:
                return None
            if "is_super = 1" in sql and admin.get("is_super") != 1:
                return None
            return admin
        return None

    def execute_many(self, sql, params=None):
        self.calls.append((sql, params))
        return len(params or ())

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        return 1

    @contextmanager
    def transaction(self):
        yield _FakeCursor(self.calls)


def _staff_rows():
    return [
        {"staff_id": i, "dept_code": D1, "staff_name": f"治疗师{i}",
         "his_account": f"{i:04d}", "role": "therapist",
         "hire_date": date(2025, 1, 1), "leave_date": None}
        for i in range(1, 5)
    ] + [
        {"staff_id": 11, "dept_code": D1, "staff_name": "评估师11",
         "his_account": "0011", "role": "assessor",
         "hire_date": date(2025, 1, 1), "leave_date": None}
    ]


def test_backfill_dry_run_does_not_write() -> None:
    from gylapi.api.rehab import backfill
    from gylapi.api.rehab.store import RehabStore

    fake = _FakeDB(_staff_rows())
    result = backfill.run_backfill(RehabStore(fake), "2025-01-01", "2025-01-12", dry_run=True)
    assert result["dry_run"] is True
    assert result["stats"]["schedule_rows"] > 0
    assert not [sql for sql, _ in fake.calls if sql.startswith("DELETE")]


def test_backfill_range_rebuild_is_idempotent() -> None:
    from gylapi.api.rehab import backfill
    from gylapi.api.rehab.store import RehabStore

    fake = _FakeDB(_staff_rows())
    store = RehabStore(fake)
    for _ in range(2):
        result = backfill.run_backfill(store, "2025-01-01", "2025-01-12", dry_run=False)
        assert result["persisted"]["schedule"] > 0
    deletes = [sql for sql, _ in fake.calls if sql.startswith("DELETE")]
    assert len(deletes) == 6  # 每次重建删除 schedule/credit/calendar 三张表
    assert all("cal_date BETWEEN %s AND %s" in sql for sql in deletes if "rehab_schedule" in sql)


def test_backfill_preserves_manual_rows() -> None:
    from gylapi.api.rehab import backfill
    from gylapi.api.rehab.store import RehabStore

    calls: list[tuple[str, object]] = []

    class _Cur:
        def execute(self, sql, params=None):
            calls.append((sql, params))

        def executemany(self, sql, params=None):
            calls.append((sql, params))

        def fetchall(self):
            sql = calls[-1][0]
            if "SELECT cal_date, slot, staff_id FROM rehab_schedule" in sql:
                return [{"cal_date": date(2025, 1, 6), "slot": "AM", "staff_id": 1}]
            return []

    class _DB(_FakeDB):
        @contextmanager
        def transaction(self):
            yield _Cur()

    result = backfill.run_backfill(
        RehabStore(_DB(_staff_rows())), "2025-01-01", "2025-01-12", dry_run=False
    )
    assert result["persisted"]["schedule"] > 0
    inserts = [c for c in calls if c[0].startswith("INSERT INTO rehab_schedule")]
    assert inserts
    assert not any(p[0] == "2025-01-06" and p[1] == "AM" and p[3] == 1
                   for p in inserts[0][1])


def test_api_import_and_confirm_gate(monkeypatch) -> None:
    from gylapi.api.rehab import router as rehab_router

    fake = _FakeDB()
    monkeypatch.setattr(rehab_router, "db", fake)
    monkeypatch.setenv("GYL_FEATURE_REHAB", "true")
    client = TestClient(create_app())

    staff = [{"科室": "一部", "姓名": "王五", "岗位": "治疗师",
              "入职日期": "2024-01-01", "his账号": "1234"}]
    no_confirm = client.post("/rehab/staff/import", json={"staff": staff})
    assert no_confirm.json()["code"] == 50000

    confirmed = client.post("/rehab/staff/import", json={"staff": staff, "confirm": "true"})
    assert confirmed.json() == {"code": 20000, "data": {"imported": 1}}


def test_edit_cell_requires_confirm(monkeypatch) -> None:
    from gylapi.api.rehab import router as rehab_router

    monkeypatch.setattr(rehab_router, "db", _FakeDB())
    monkeypatch.setenv("GYL_FEATURE_REHAB", "true")
    client = TestClient(create_app())
    payload = {
        "cal_date": "2026-12-14", "slot": "AM", "staff_id": 1,
        "dept_code": D1, "role": "therapist", "slot_type": "duty",
    }
    assert client.post("/rehab/schedule/cell", json=payload).json()["code"] == 50000
    payload["confirm"] = "true"
    assert client.post("/rehab/schedule/cell", json=payload).json()["code"] == 20000


def _delete_cell_client(monkeypatch, calls, rows, admin_row=None):
    """构造一个可观测 SQL、且能返回指定行的假库，供单元格删除测试复用。"""
    from gylapi.api.rehab import router as rehab_router

    class _Cur:
        def execute(self, sql, params=None):
            calls.append((sql, params))

        def executemany(self, sql, params=None):
            calls.append((sql, params))

        def fetchall(self):
            sql = calls[-1][0]
            for marker, value in rows.items():
                if marker in sql:
                    return value
            return []

    class _DB(_FakeDB):
        @contextmanager
        def transaction(self):
            yield _Cur()

    monkeypatch.setattr(rehab_router, "db", _DB(admin_row=admin_row))
    monkeypatch.setenv("GYL_FEATURE_REHAB", "true")
    return TestClient(create_app())


def test_delete_cell_requires_confirm(monkeypatch) -> None:
    client = _delete_cell_client(monkeypatch, [], {})
    body = client.post("/rehab/schedule/cell", json={
        "action": "delete", "cal_date": "2026-12-14", "slot": "AM",
        "staff_id": 1, "dept_code": D1, "role": "therapist",
    }).json()
    assert body["code"] == 50000
    assert "confirm" in body["res"]


def test_delete_comp_leave_cell_refunds_credit(monkeypatch) -> None:
    calls: list[tuple[str, object]] = []
    client = _delete_cell_client(monkeypatch, calls, {
        "SELECT slot_type, source, credit_key FROM rehab_schedule": [
            {"slot_type": "comp_leave", "credit_key": "2026-12-07|manual|1"}
        ],
    })
    body = client.post("/rehab/schedule/cell", json={
        "action": "delete", "confirm": "true", "cal_date": "2026-12-14",
        "slot": "AM", "staff_id": 1, "dept_code": D1, "role": "therapist",
    }).json()
    assert body["code"] == 20000, body
    assert body["data"]["action"] == "delete"
    assert body["data"]["refunded"] == 1
    refunds = [c for c in calls if c[0].startswith("UPDATE rehab_comp_credit SET remaining_half_days")]
    assert len(refunds) == 1
    assert "LEAST(earned_half_days, remaining_half_days + 1)" in refunds[0][0]
    assert refunds[0][1] == ("2026-12-07|manual|1",)
    assert any(c[0].startswith("DELETE FROM rehab_schedule WHERE cal_date") for c in calls)


def test_delete_duty_cell_resettles_credit(monkeypatch) -> None:
    calls: list[tuple[str, object]] = []
    client = _delete_cell_client(monkeypatch, calls, {
        "SELECT slot_type, source, credit_key FROM rehab_schedule": [
            {"slot_type": "duty", "credit_key": ""}
        ],
        "SELECT credit_key, remaining_half_days, earned_half_days FROM rehab_comp_credit": [
            {"credit_key": "2026-12-14|manual|1", "remaining_half_days": 0, "earned_half_days": 1}
        ],
    })
    body = client.post("/rehab/schedule/cell", json={
        "action": "delete", "confirm": "true", "cal_date": "2026-12-14",
        "slot": "PM", "staff_id": 1, "dept_code": D1, "role": "therapist",
    }).json()
    assert body["code"] == 20000, body
    assert body["data"]["refunded"] == 0
    assert not [c for c in calls if "LEAST(earned_half_days" in c[0]]
    restore = [c for c in calls if c[0].startswith("UPDATE rehab_schedule SET slot_type")]
    assert restore and restore[0][1][0] == "admin"
    assert any(c[0].startswith("DELETE FROM rehab_comp_credit WHERE staff_id") for c in calls)


# ---------------------------------------------------------------------------
# 操作记录 / 管理员权限
# ---------------------------------------------------------------------------

def test_schema_has_audit_and_admin_tables() -> None:
    from pathlib import Path

    sql = (Path(__file__).parents[1] / "api/rehab/sql/rehab_schema.sql").read_text()
    assert "CREATE TABLE IF NOT EXISTS rehab_change_log" in sql
    assert "CREATE TABLE IF NOT EXISTS rehab_admin" in sql
    assert "his_account VARCHAR(32)" in sql
    assert "('王辉', '0395', 1, 'system')" in sql
    assert "('刘春敏', '0392', 1, 'system')" in sql
    for name in ("王辉", "刘春敏", "崔世阳"):
        assert f"'{name}'" in sql


def test_schedule_edit_writes_audit_log(monkeypatch) -> None:
    calls: list[tuple[str, object]] = []
    client = _delete_cell_client(monkeypatch, calls, {
        "SELECT staff_name FROM rehab_staff": [{"staff_name": "治疗师1"}],
    })
    body = client.post("/rehab/schedule/cell", json={
        "confirm": "true", "operator": "刘春敏", "cal_date": "2026-12-14",
        "slot": "PM", "staff_id": 1, "dept_code": D1, "role": "therapist",
        "slot_type": "duty",
    }).json()
    assert body["code"] == 20000, body
    logs = [c for c in calls if c[0].startswith("INSERT INTO rehab_change_log")]
    assert len(logs) == 1
    assert logs[0][1][1] == "刘春敏"
    assert logs[0][1][2] == "schedule_upsert"
    assert logs[0][1][4].startswith("2026-12-14|PM|1")
    # 审计记录必须能看出改了谁：对象、摘要、详情前后值都带姓名。
    assert "治疗师1" in logs[0][1][4]
    assert "治疗师1" in logs[0][1][5]
    assert "治疗师1" in logs[0][1][7]


def test_super_admin_can_add_admin(monkeypatch) -> None:
    calls: list[tuple[str, object]] = []
    client = _delete_cell_client(monkeypatch, calls, {}, admin_row={
        "admin_id": 1, "admin_name": "刘春敏", "is_super": 1,
    })
    body = client.post("/rehab/admin/add", json={
        "confirm": "true", "operator": "刘春敏", "admin_name": "新管理员",
        "his_account": "0123",
    }).json()
    assert body["code"] == 20000, body
    assert body["data"]["is_super"] is False
    assert body["data"]["his_account"] == "0123"
    inserts = [c for c in calls if c[0].startswith("INSERT INTO rehab_admin")]
    assert len(inserts) == 1 and inserts[0][1] == ("新管理员", "0123", 0, "刘春敏")
    logs = [c for c in calls if c[0].startswith("INSERT INTO rehab_change_log")]
    assert len(logs) == 1
    assert "0123" in logs[0][1][5] and "0123" in logs[0][1][7]


def test_plain_admin_cannot_add_admin(monkeypatch) -> None:
    calls: list[tuple[str, object]] = []
    client = _delete_cell_client(monkeypatch, calls, {}, admin_row={
        "admin_id": 2, "admin_name": "张三", "is_super": 0,
    })
    body = client.post("/rehab/admin/add", json={
        "confirm": "true", "operator": "张三", "admin_name": "李四",
    }).json()
    assert body["code"] == 50000
    assert "超级管理员" in body["res"]
    assert not [c for c in calls if c[0].startswith("INSERT INTO rehab_admin")]


def test_plain_admin_can_delete_admin(monkeypatch) -> None:
    calls: list[tuple[str, object]] = []
    client = _delete_cell_client(monkeypatch, calls, {}, admin_row={
        "admin_id": 2, "admin_name": "张三", "is_super": 0,
    })
    body = client.post("/rehab/admin/delete", json={
        "confirm": "true", "operator": "张三", "admin_name": "李四",
    }).json()
    assert body["code"] == 20000, body
    assert any(c[0].startswith("DELETE FROM rehab_admin") for c in calls)
    assert any(c[0].startswith("INSERT INTO rehab_change_log") for c in calls)


def test_non_admin_cannot_edit_schedule(monkeypatch) -> None:
    calls: list[tuple[str, object]] = []
    client = _delete_cell_client(monkeypatch, calls, {}, admin_row={})
    body = client.post("/rehab/schedule/cell", json={
        "confirm": "true", "operator": "外部人员", "cal_date": "2026-12-14",
        "slot": "AM", "staff_id": 1, "dept_code": D1, "role": "therapist",
        "slot_type": "duty",
    }).json()
    assert body["code"] == 50000
    assert "不是康复排班管理员" in body["res"]
    assert not [c for c in calls if "INSERT INTO rehab_schedule" in c[0]]


def test_seed_admins_cannot_be_deleted() -> None:
    from gylapi.api.rehab.service import RehabError
    from gylapi.api.rehab.store import RehabStore

    store = RehabStore(_FakeDB())
    for name in ("王辉", "刘春敏", "崔世阳"):
        with pytest.raises(RehabError, match="种子超级管理员不可删除"):
            store.delete_admin(name, operator="刘春敏")


def test_change_log_route_filters(monkeypatch) -> None:
    fake = _FakeDB()
    from gylapi.api.rehab import router as rehab_router

    monkeypatch.setattr(rehab_router, "db", fake)
    monkeypatch.setenv("GYL_FEATURE_REHAB", "true")
    client = TestClient(create_app())
    body = client.get("/rehab/change-log", params={
        "start_date": "2026-12-01", "end_date": "2026-12-31",
        "action": "schedule_upsert", "operator": "刘春敏", "keyword": "排班",
    }).json()
    assert body["code"] == 20000, body
    sql = [c[0] for c in fake.calls if "FROM rehab_change_log" in c[0]][0]
    for marker in ("op_time >=", "op_time <=", "action = %s", "operator = %s", "LIKE"):
        assert marker in sql


# ---------------------------------------------------------------------------
# 年假 / 调休一月窗口 / 兼岗主档案
# ---------------------------------------------------------------------------

def test_credit_window_one_month_and_no_cross_year() -> None:
    from gylapi.api.rehab.service import credit_window

    assert credit_window(date(2026, 3, 15)) == (date(2026, 3, 16), date(2026, 4, 15))
    assert credit_window(date(2026, 12, 20)) == (date(2026, 12, 21), date(2026, 12, 31))
    assert credit_window(date(2026, 1, 31))[1] == date(2026, 2, 28)
    start, end = credit_window(date(2026, 12, 31))
    assert start > end  # 12/31 值班的调休当年作废，不跨年累积


def test_annual_leave_days_default_and_configurable() -> None:
    from gylapi.api.rehab.service import RehabError, parse_annual_leave_days, staff_from_dict

    base = {"staff_id": 1, "dept_code": D1, "staff_name": "甲",
            "role": "therapist", "hire_date": "2025-01-01"}
    assert staff_from_dict(base).annual_leave_days == 5
    assert staff_from_dict({**base, "annual_leave_days": 8}).annual_leave_days == 8
    assert staff_from_dict({**base, "annual_leave_days": 0}).annual_leave_days == 0
    with pytest.raises(RehabError):
        parse_annual_leave_days(31)
    with pytest.raises(RehabError):
        parse_annual_leave_days("abc")


def test_annual_leave_distributed_without_credit() -> None:
    from gylapi.api.rehab import calendar_data
    from gylapi.api.rehab.service import Staff, generate_schedule

    people = (
        Staff(1, D1, "甲", "therapist", date(2025, 1, 1), annual_leave_days=5),
        Staff(2, D1, "乙", "therapist", date(2025, 1, 1), annual_leave_days=10),
    )
    res = generate_schedule(
        people, date(2025, 1, 1), date(2025, 12, 31),
        calendar_data.holiday_map((2025,)), calendar_data.makeup_set((2025,)),
    )
    annual = [r for r in res["schedule_rows"] if r.slot_type == "annual_leave"]
    assert len([r for r in annual if r.staff_id == 1]) == 10   # 5 天 × 2 半天
    assert len([r for r in annual if r.staff_id == 2]) == 20   # 10 天 × 2 半天
    assert len({r.cal_date.month for r in annual if r.staff_id == 1}) >= 8
    # 年假只落在工作日行政班，不产生调休额度
    assert all(r.slot not in ("AM", "PM") or r.credit_key == "" for r in annual)
    assert not [c for c in res["credit_rows"] if c.remaining_half_days < 0]


def test_dual_role_staff_shares_primary_and_consumes_all_credit() -> None:
    from gylapi.api.rehab import calendar_data
    from gylapi.api.rehab.service import Staff, generate_schedule

    people = (
        Staff(1, D1, "兼岗", "therapist", date(2025, 1, 1), annual_leave_days=0),
        Staff(2, D1, "兼岗", "assessor", date(2025, 1, 1), annual_leave_days=0),
    )
    res = generate_schedule(
        people, date(2025, 1, 1), date(2025, 1, 31),
        calendar_data.holiday_map((2025,)), calendar_data.makeup_set((2025,)),
    )
    assert {r.staff_id for r in res["schedule_rows"]} == {1}
    assert all(c.staff_id == 1 for c in res["credit_rows"])
    # 元旦值班的调休窗口（1/2~2/1）大部分落在本区间内，应能全部休完；
    # 月末值班的窗口跨到 2 月，不在本次生成区间内，不作断言。
    jan1 = [c for c in res["credit_rows"] if c.source_date == date(2025, 1, 1)]
    assert jan1 and all(c.remaining_half_days == 0 for c in jan1)


# ---------------------------------------------------------------------------
# 2027 元旦补齐 / 拷贝上周 / 特殊操作人
# ---------------------------------------------------------------------------

def test_2027_new_year_fills_last_week() -> None:
    from gylapi.api.rehab import calendar_data

    days = {d for d, _ in calendar_data.holiday_days(2027)}
    assert date(2027, 1, 1) in days
    # 1/2-1/3 是自然周末，不额外记为节假日。
    assert date(2027, 1, 2) not in days and date(2027, 1, 3) not in days


def test_special_admin_has_full_permissions() -> None:
    from gylapi.api.rehab.store import RehabStore

    store = RehabStore(_FakeDB(admin_row={}))
    assert store.is_admin("admin") is True
    assert store.is_super_admin("ADMIN") is True
    assert store.is_admin("外部人员") is False


def test_special_admin_can_add_admin(monkeypatch) -> None:
    calls: list[tuple[str, object]] = []
    client = _delete_cell_client(monkeypatch, calls, {}, admin_row={})
    body = client.post("/rehab/admin/add", json={
        "confirm": "true", "operator": "admin", "admin_name": "新管理员",
        "his_account": "0123",
    }).json()
    assert body["code"] == 20000, body
    assert any(c[0].startswith("INSERT INTO rehab_admin") for c in calls)


def test_copy_week_requires_confirm(monkeypatch) -> None:
    client = _delete_cell_client(monkeypatch, [], {})
    body = client.post("/rehab/schedule/copy", json={"target_start": "2026-12-21"}).json()
    assert body["code"] == 50000
    assert "confirm" in body["res"]


def test_copy_week_recomputes_credit(monkeypatch) -> None:
    calls: list[tuple[str, object]] = []
    client = _delete_cell_client(monkeypatch, calls, {
        "FROM rehab_schedule WHERE cal_date BETWEEN %s AND %s AND slot_type IN": [
            {"cal_date": date(2026, 12, 14), "slot": "AM", "staff_id": 1,
             "dept_code": D1, "role": "therapist", "slot_type": "duty", "holiday_name": ""},
        ],
        "SELECT slot FROM rehab_schedule WHERE staff_id = %s AND cal_date = %s AND slot_type": [
            {"slot": "AM"},
        ],
        "SELECT cal_date, slot FROM rehab_schedule WHERE staff_id = %s AND cal_date BETWEEN": [],
    })
    body = client.post("/rehab/schedule/copy", json={
        "confirm": "true", "operator": "刘春敏", "target_start": "2026-12-21",
    }).json()
    assert body["code"] == 20000, body
    assert body["data"]["source_start"] == "2026-12-14"
    assert body["data"]["copied"] == 1
    assert body["data"]["settled"] == 1
    assert any(c[0].startswith("INSERT INTO rehab_comp_credit") for c in calls)
    assert any(c[0].startswith("INSERT INTO rehab_change_log") for c in calls)
