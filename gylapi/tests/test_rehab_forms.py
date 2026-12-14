"""康复电子文书：模板 schema、docx 草稿转换、路由注册与 DB 规范。"""

from __future__ import annotations

import copy
import inspect
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gylapi.main import create_app
from gylapi.tests.test_contracts import iter_public_routes

DOCX_DIR = Path(__file__).resolve().parents[1] / "api" / "rehab" / "data" / "康复文书2026年12月"


def _paths() -> set[str]:
    return {path for path, _ in iter_public_routes(create_app())}


def test_flag_default_off_has_no_form_routes() -> None:
    paths = _paths()
    assert not any(path.startswith("/rehab/forms/") for path in paths)


def test_routes_registered_with_rehab_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GYL_FEATURE_REHAB", "true")
    paths = _paths()
    assert "/rehab/forms/bootstrap" in paths
    assert "/rehab/forms/template/save" in paths
    assert "/rehab/forms/template/update" in paths
    assert "/rehab/forms/record/save" in paths
    assert "/rehab/forms/preset/pref" in paths
    assert "/rehab/forms/record/sign" in paths


def test_form_routes_are_directly_matchable(monkeypatch: pytest.MonkeyPatch) -> None:
    """嵌套 include_router 在 FastAPI 下只出现在快照、实际匹配不到，需直接注册。"""
    monkeypatch.setenv("GYL_FEATURE_REHAB", "true")
    client = TestClient(create_app())
    resp = client.get("/rehab/forms/bootstrap", params={"operator": "刘春敏"})
    assert resp.status_code == 200
    assert resp.json().get("error", {}).get("code") != "not_found"


def test_routes_are_sync() -> None:
    from gylapi.api.rehab.forms import router as form_router

    for name in ("bootstrap", "save_template", "update_template", "publish_template", "import_docx",
                 "import_log", "save_record", "submit_record", "get_preset_pref", "save_preset_pref", "sign_record"):
        assert not inspect.iscoroutinefunction(getattr(form_router, name)), name


def test_no_module_level_mutable_state() -> None:
    from gylapi.api.rehab.forms import converter, router, schema, store

    for module in (converter, router, schema, store):
        mutable = {
            name for name, value in vars(module).items()
            if isinstance(value, (dict, set, list)) and not name.startswith("__")
        }
        assert not mutable, f"{module.__name__}: {mutable}"
        assert not {"lru_cache", "threading", "Lock"} & set(vars(module))


def test_sql_has_no_business_value_fstring() -> None:
    from gylapi.api.rehab.forms import store

    src = inspect.getsource(store)
    sql_lines = [
        line for line in src.splitlines()
        if re.search(r"\b(SELECT|INSERT|UPDATE|DELETE)\b", line)
    ]
    for line in sql_lines:
        assert not re.search(r"\{(patient_id|operator|values|template_id|session_id)\}", line), line


def test_form_board_served_from_same_origin() -> None:
    from fastapi import FastAPI
    from gylapi.health import router

    app = FastAPI()
    app.include_router(router)
    resp = TestClient(app).get("/rehab-forms-board")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "/rehab/forms/bootstrap" in resp.text


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------

def test_schema_normalizes_merged_cells_and_generates_stable_keys() -> None:
    from gylapi.api.rehab.forms.schema import field_count, validate_template

    raw = {
        "sheet": {"code": "test_a", "name": "测试单据", "stages": ["initial", "mid"], "page": {"size": "A4"}},
        "blocks": [
            {"kind": "text", "t": "说明"},
            {"kind": "table", "stage": "initial", "cols_mm": [20, 80], "rows": [
                {"cells": [
                    {"r": 0, "c": 0, "rowSpan": 2, "text": "项目", "align": "center", "bold": True},
                    {"r": 0, "c": 1, "parts": [
                        {"type": "checkbox", "label": "清醒"},
                        {"type": "image", "label": "图", "no_label": True, "gap": 10, "img_pos": "top"},
                        {"t": "  "},
                    ]},
                ]},
                {"cells": [{"r": 1, "c": 1, "parts": [{"type": "text", "label": "填空"}]}]},
            ]},
        ],
    }
    result = validate_template(raw)
    assert result["sheet"]["stages"] == ["initial", "mid"]
    assert result["blocks"][1]["stage"] == "initial"
    cell = result["blocks"][1]["rows"][0]["cells"][0]
    assert cell["rowSpan"] == 2 and cell["colSpan"] == 1
    assert cell["align"] == "center" and cell["bold"] is True
    keys = [part["key"] for part in result["blocks"][1]["rows"][0]["cells"][1]["parts"] if "type" in part]
    assert keys[0].startswith("test_a.") and "清醒" in keys[0]
    assert field_count(result) == 3
    img_part = [p for p in result["blocks"][1]["rows"][0]["cells"][1]["parts"] if p.get("type") == "image"][0]
    assert img_part["no_label"] is True and img_part["gap"] == 10 and img_part["img_pos"] == "top"
    assert raw["blocks"][1]["rows"][0]["cells"][1]["parts"][0].get("key") is None


def test_schema_accepts_check_other_field() -> None:
    """「其它（勾选后填写）」组件必须能通过模板校验，否则无法保存/发布。"""
    from gylapi.api.rehab.forms.schema import field_count, validate_template

    raw = {
        "sheet": {"code": "other_sheet", "name": "其它测试", "stages": ["initial"]},
        "blocks": [{"kind": "table", "stage": "initial", "cols_mm": [80], "rows": [
            {"cells": [{"r": 0, "c": 0, "parts": [
                {"type": "check_other", "label": "其它", "no_label": True},
            ]}]},
        ]}],
    }
    result = validate_template(raw)
    part = result["blocks"][0]["rows"][0]["cells"][0]["parts"][0]
    assert part["type"] == "check_other" and part["key"]
    assert field_count(result) == 1


def test_schema_accepts_computed_field() -> None:
    """自动计算字段必须能通过模板校验，否则带总分的 Berg 模板无法保存。"""
    from gylapi.api.rehab.forms.schema import field_count, validate_template

    raw = {
        "sheet": {"code": "computed_sheet", "name": "自动计算测试", "stages": ["initial"]},
        "blocks": [{"kind": "table", "stage": "initial", "cols_mm": [80], "rows": [
            {"cells": [{"r": 0, "c": 0, "parts": [
                {"type": "radio", "label": "评分1", "options": ["0", "1", "2"]},
                {"type": "radio", "label": "评分2", "options": ["0", "1", "2"]},
                {"type": "computed", "label": "总分", "computed": "sum(a,b)"},
            ]}]},
        ]}],
    }
    result = validate_template(raw)
    parts = result["blocks"][0]["rows"][0]["cells"][0]["parts"]
    total = [p for p in parts if p.get("type") == "computed"][0]
    assert total["key"] and total["computed"] == "sum(a,b)"
    assert field_count(result) == 3


def test_schema_preserves_score_range() -> None:
    """权威量表总分的满分范围必须被保存，否则刷新后满分校验失效。"""
    from gylapi.api.rehab.forms.schema import validate_template

    raw = {
        "sheet": {"code": "score_range", "name": "满分校验", "stages": []},
        "blocks": [{"kind": "table", "cols_mm": [80], "rows": [
            {"cells": [{"r": 0, "c": 0, "parts": [
                {"type": "computed", "label": "总分", "computed": "sum(a)",
                 "score_min": 0, "score_max": 56, "score_hint": "（满分 56）"},
            ]}]},
        ]}],
    }
    parts = validate_template(raw)["blocks"][0]["rows"][0]["cells"][0]["parts"]
    total = parts[0]
    assert total["score_min"] == 0.0 and total["score_max"] == 56.0
    assert total["score_hint"] == "（满分 56）"

    # 非法范围值应被清除，不污染前端校验
    raw["blocks"][0]["rows"][0]["cells"][0]["parts"][0]["score_max"] = "abc"
    parts2 = validate_template(raw)["blocks"][0]["rows"][0]["cells"][0]["parts"]
    assert "score_max" not in parts2[0]


def test_schema_preserves_group_cols_with_float_precision() -> None:
    """行级列宽必须随模板保存且保留小数，否则每行独立列宽在保存后丢失或总宽漂移。"""
    from gylapi.api.rehab.forms.schema import validate_template

    raw = {
        "sheet": {"code": "groupcol_sheet", "name": "行级列宽测试", "stages": ["initial"]},
        "blocks": [{"kind": "table", "stage": "initial", "cols_mm": [120, 60, 20],
                    "group_cols": {"0": [120.5, 59.25, 20.25], "12": [100.1, 70.2, 29.7]},
                    "rows": [
                        {"cells": [{"r": 0, "c": 0, "parts": []}]},
                        {"cells": [{"r": 1, "c": 0, "parts": []}]},
                    ]}],
    }
    result = validate_template(raw)
    block = result["blocks"][0]
    assert block["group_cols"]["0"] == [120.5, 59.25, 20.25]
    assert block["group_cols"]["12"] == [100.1, 70.2, 29.7]


def test_schema_column_mode_and_float_width() -> None:
    """列宽模式与小数宽度必须随模板保存：默认整表对齐，避免跨行错位。"""
    from gylapi.api.rehab.forms.schema import validate_template

    base = {
        "sheet": {"code": "colmode_sheet", "name": "列宽模式测试", "stages": ["initial"]},
        "blocks": [{"kind": "table", "stage": "initial", "cols_mm": [60.125, 119.875],
                    "rows": [{"cells": [{"r": 0, "c": 0, "parts": []}]}]}],
    }
    aligned = validate_template(base)["blocks"][0]
    assert aligned["col_mode"] == "aligned"
    assert aligned["cols_mm"] == [60.125, 119.875]

    raw = copy.deepcopy(base)
    raw["blocks"][0]["col_mode"] = "free"
    free = validate_template(raw)["blocks"][0]
    assert free["col_mode"] == "free"


def test_schema_rejects_duplicate_key_and_unknown_type() -> None:
    from gylapi.api.rehab.forms.schema import FormSchemaError, validate_template

    base = {"sheet": {"code": "x", "name": "x"}, "blocks": []}
    dup = {
        **base,
        "blocks": [{"kind": "table", "rows": [{"cells": [
            {"r": 0, "c": 0, "parts": [{"type": "text", "key": "same"}]},
            {"r": 0, "c": 1, "parts": [{"type": "text", "key": "same"}]},
        ]}]}],
    }
    with pytest.raises(FormSchemaError, match="key 重复"):
        validate_template(dup)
    with pytest.raises(FormSchemaError, match="字段类型不支持"):
        validate_template({**base, "blocks": [{"kind": "table", "rows": [{"cells": [
            {"r": 0, "c": 0, "parts": [{"type": "danger"}]},
        ]}]}]})


# ---------------------------------------------------------------------------
# converter
# ---------------------------------------------------------------------------

def test_docx_converter_splits_neuro_and_heart_sheets() -> None:
    from gylapi.api.rehab.forms.converter import docx_to_draft, list_docx

    files = list_docx(DOCX_DIR)
    assert "1新神经康复评定记录单（治疗师）.docx" in files
    neuro = docx_to_draft(DOCX_DIR / "1新神经康复评定记录单（治疗师）.docx")
    # 初期/中期/末期合并为一份评估单，治疗记录单仍是另一份。
    assert len(neuro["sheets"]) == 2
    merged = neuro["sheets"][0]
    assert merged["sheet"]["stages"] == ["initial", "mid", "final"]
    tables = [block for block in merged["blocks"] if block["kind"] == "table"]
    assert [block.get("stage") for block in tables] == ["", "initial", "mid", "final"]
    assert any("姓名" in str(part.get("t") or "")
               for cell in tables[0]["rows"][1]["cells"] for part in cell["parts"])
    header_parts = [part for cell in tables[0]["rows"][1]["cells"] for part in cell["parts"]]
    assert any(part.get("t") == "\n" for part in header_parts)
    header_labels = {part.get("label") for part in header_parts if part.get("type") == "text"}
    assert {"姓名", "性别", "年龄", "病区", "床号", "住院号", "主诉", "诊断"} <= header_labels
    header_fields = [part for part in header_parts if part.get("type") == "text"]
    assert all(part.get("no_label") is True for part in header_fields)
    assert all(part.get("gap", 0) > 0 for part in header_fields)
    dense = max(
        (cell for row in tables[0]["rows"] for cell in row["cells"]),
        key=lambda cell: sum(1 for part in cell["parts"] if part.get("type")),
    )
    assert sum(1 for part in dense["parts"] if part.get("type")) > 4
    assert sum(1 for part in dense["parts"] if part.get("t") == "\n") >= 3
    assert any("记录单" in sheet["sheet"]["name"] for sheet in neuro["sheets"])

    heart = docx_to_draft(DOCX_DIR / "3新心脏康复评定记录表（治疗师）.docx")
    assert len(heart["sheets"]) == 3
    assert {sheet["sheet"]["kind"] for sheet in heart["sheets"]} == {"info", "assessment", "record"}


def test_docx_converter_keeps_spans_and_creates_fields() -> None:
    from gylapi.api.rehab.forms.converter import docx_to_draft

    draft = docx_to_draft(DOCX_DIR / "13构音障碍评定记录表（Frenchay构音障碍评定）.docx")
    table = next(block for block in draft["sheets"][0]["blocks"] if block["kind"] == "table")
    assert any(cell["rowSpan"] > 1 for row in table["rows"] for cell in row["cells"])
    assert any(cell["colSpan"] > 1 for row in table["rows"] for cell in row["cells"])
    assert any("parts" in cell and cell["parts"] for row in table["rows"] for cell in row["cells"])


def test_converter_output_passes_schema_validation() -> None:
    from gylapi.api.rehab.forms.converter import docx_to_draft
    from gylapi.api.rehab.forms.schema import validate_template

    for name in (
        "1新神经康复评定记录单（治疗师）.docx",
        "3新心脏康复评定记录表（治疗师）.docx",
        "16吞咽障碍评定记录表.docx",
    ):
        draft = docx_to_draft(DOCX_DIR / name)
        for sheet in draft["sheets"]:
            validate_template(sheet)


def _minimal_template(code: str = "NEURO01", name: str = "测试单") -> dict:
    """满足 validate_template 的最小模板。"""
    return {
        "sheet": {"code": code, "name": name, "kind": "assessment", "stages": [], "page": {"margin_mm": [15, 15, 15, 15]}},
        "blocks": [{
            "kind": "table", "key": "t1", "cols_mm": [100],
            "rows": [{"cells": [{"c": 0, "parts": [{"type": "text", "key": "k1", "label": "姓名"}]}]}],
        }],
    }


class _FakeCursor:
    def __init__(self) -> None:
        self.lastrowid = 100
        self.executed: list[tuple[str, tuple]] = []

    def execute(self, sql: str, params: tuple = ()) -> None:
        self.executed.append((" ".join(sql.split()), tuple(params or ())))


class _FakeDB:
    """按调用序列返回预设结果，并记录 cursor 上的写操作。"""

    def __init__(self, *, draft: dict | None, max_v: int, deleted: int = 0) -> None:
        self.draft = draft
        self.max_v = max_v
        self.cur = _FakeCursor()
        self.queries: list[str] = []
        self._get_row = {
            "template_id": (draft or {}).get("template_id", 100),
            "sheet_code": "NEURO01", "name": "测试单", "version": (draft or {}).get("version", 1),
            "status": "draft", "group_code": "rehab_forms", "source_hash": "",
            "created_by": "刘春敏", "remark": "", "published_at": None, "created_at": "2026-12-12 00:00:00",
            "updated_at": "2026-12-12 17:00:00",
            "deleted": deleted, "deleted_at": None, "deleted_by": "",
            "schema_json": __import__("json").dumps(_minimal_template(), ensure_ascii=False),
        }

    def query_all(self, sql: str, params=None):
        s = " ".join(sql.split())
        self.queries.append(s)
        return []

    def query_one(self, sql: str, params=None):
        s = " ".join(sql.split())
        self.queries.append(s)
        if "status = %s" in s and "ORDER BY version DESC" in s:
            return self.draft
        if "MAX(version)" in s:
            return {"v": self.max_v}
        if s.startswith("SELECT template_id") and "FROM rehab_form_template" in s:
            return dict(self._get_row)
        return None

    def transaction(self):
        cur = self.cur

        class _Ctx:
            def __enter__(self):
                return cur

            def __exit__(self, *exc):
                return False

        return _Ctx()


def test_save_reuses_draft_version_without_insert() -> None:
    """同一单子已有草稿：覆盖同版本，不 INSERT、不查 MAX(version)。"""
    from gylapi.api.rehab.forms.store import FormStore

    db = _FakeDB(draft={"template_id": 55, "version": 3}, max_v=9)
    item = FormStore(db).save_template(_minimal_template(), "刘春敏", remark="设计器保存")
    writes = [sql for sql, _ in db.cur.executed]
    assert not any(sql.startswith("INSERT INTO rehab_form_template") for sql in writes), "草稿应覆盖而非新增"
    assert any(sql.startswith("UPDATE rehab_form_template") for sql in writes), "应走 UPDATE"
    assert not any("MAX(version)" in sql for sql in db.queries), "有草稿时不应计算新版本"
    assert item["template_id"] == 55, "覆盖应复用同一 template_id"


def test_save_creates_new_version_when_no_draft() -> None:
    """没有草稿：按 MAX(version)+1 新建。"""
    from gylapi.api.rehab.forms.store import FormStore

    db = _FakeDB(draft=None, max_v=4)
    item = FormStore(db).save_template(_minimal_template(code="NEURO02"), "刘春敏", remark="设计器保存")
    writes = [sql for sql, _ in db.cur.executed]
    assert any(sql.startswith("INSERT INTO rehab_form_template") for sql in writes), "无草稿应 INSERT"
    assert any("MAX(version)" in sql for sql in db.queries), "无草稿应计算新版本"
    # 校验写入的版本号参数：INSERT 的值元组里第 4 位是 version（列顺序 group,code,name,version,...）
    ins = [(sql, params) for sql, params in db.cur.executed if sql.startswith("INSERT INTO rehab_form_template")][0]
    assert ins[1][3] == 5, "新版本为 MAX+1"


def test_save_ignores_soft_deleted_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    """已软删除的草稿不能复用，否则保存后发布报「模板不存在」。"""
    from gylapi.api.rehab.forms.store import FormStore

    db = _FakeDB(draft={"template_id": 7, "version": 2}, max_v=9)
    original = db.query_one

    def query_one(sql, params=None):
        flat = " ".join(sql.split())
        if "status = %s" in flat and "deleted = 0" in flat:
            return None  # 已删除草稿被过滤掉
        return original(sql, params)

    monkeypatch.setattr(db, "query_one", query_one)
    FormStore(db).save_template(_minimal_template(code="REVIVE01"), "刘春敏")
    inserts = [(sql, params) for sql, params in db.cur.executed if sql.startswith("INSERT INTO rehab_form_template")]
    assert inserts and inserts[0][1][3] == 10, "应新建版本而不是复用已删除草稿"
    assert not any(sql.startswith("UPDATE rehab_form_template") for sql, _ in db.cur.executed)

    # 复用有效草稿时，UPDATE 必须清掉 deleted 标记
    db2 = _FakeDB(draft={"template_id": 22, "version": 5}, max_v=9)
    FormStore(db2).save_template(_minimal_template(), "刘春敏")
    ups = [sql for sql, _ in db2.cur.executed if sql.startswith("UPDATE rehab_form_template")]
    assert ups and "deleted = 0" in ups[0], "覆盖草稿需确保 deleted 复位"


def test_save_return_has_key_fields_when_requery_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """保存后回查失败也不能让前端提示 undefined。"""
    from gylapi.api.rehab.forms import store as store_mod

    db = _FakeDB(draft=None, max_v=6)
    monkeypatch.setattr(store_mod.FormStore, "get_template", lambda self, **kwargs: None)
    item = store_mod.FormStore(db).save_template(_minimal_template(code="FALLBACK01"), "刘春敏")
    assert item["sheet_code"] == "FALLBACK01"
    assert item["version"] == 7
    assert item["name"] == "测试单"
    assert item["template_id"] > 0
    assert item["schema"]["sheet"]["code"] == "FALLBACK01"


def test_list_templates_filters_deleted_by_default() -> None:
    """默认列表排除已删除模板；include_deleted=True 才全量返回。"""
    from gylapi.api.rehab.forms.store import FormStore

    db = _FakeDB(draft=None, max_v=1)
    FormStore(db).list_templates()
    assert any("deleted = 0" in q for q in db.queries), "默认应带 deleted = 0 过滤"
    db2 = _FakeDB(draft=None, max_v=1)
    FormStore(db2).list_templates(include_deleted=True)
    assert not any("deleted = 0" in q for q in db2.queries), "include_deleted 时不应过滤"
    # 列表列必须带 deleted 标记，供前端识别已删除行；同时返回创建/编辑时间供列表展示
    assert any("deleted, deleted_at, deleted_by" in q for q in db.queries)
    assert any("created_at, updated_at" in q for q in db.queries)


def test_get_template_returns_deleted_flag() -> None:
    """get_template 必须返回 deleted 列，delete/restore 才能正确判断状态。"""
    from gylapi.api.rehab.forms.store import FormStore

    db = _FakeDB(draft=None, max_v=1, deleted=1)
    item = FormStore(db).get_template(template_id=100, include_deleted=True)
    assert item and item.get("deleted") == 1
    assert "deleted, deleted_at, deleted_by" in db.queries[-1]


def test_delete_template_marks_and_logs() -> None:
    """软删除写 deleted=1 并落审计，重复删除抛错。"""
    from gylapi.api.rehab.forms.store import FormStore
    from gylapi.api.rehab.forms.store import FormError

    db = _FakeDB(draft=None, max_v=1, deleted=0)
    store = FormStore(db)
    result = store.delete_template(100, "刘春敏")
    assert result == {"template_id": 100, "deleted": 1}
    upd = [(sql, p) for sql, p in db.cur.executed if sql.startswith("UPDATE rehab_form_template SET deleted = 1")]
    assert upd and "deleted_by" in upd[0][0]
    # 模拟已删除后再删
    db2 = _FakeDB(draft=None, max_v=1, deleted=1)
    with pytest.raises(FormError):
        FormStore(db2).delete_template(100, "刘春敏")


def test_restore_template_clears_flags_and_validates() -> None:
    """恢复写 deleted=0 并清空字段；未删除的模板恢复应抛错。"""
    from gylapi.api.rehab.forms.store import FormStore
    from gylapi.api.rehab.forms.store import FormError

    db = _FakeDB(draft=None, max_v=1, deleted=1)
    result = FormStore(db).restore_template(100, "刘春敏")
    assert result == {"template_id": 100, "deleted": 0}
    upd = [(sql, p) for sql, p in db.cur.executed if sql.startswith("UPDATE rehab_form_template SET deleted = 0")]
    assert upd and "deleted_at = NULL" in upd[0][0]
    db2 = _FakeDB(draft=None, max_v=1, deleted=0)
    with pytest.raises(FormError):
        FormStore(db2).restore_template(100, "刘春敏")


def test_history_aggregates_across_sessions_and_filters_template() -> None:
    """在线填单历史：按患者跨会话聚合记录、带会话信息、按更新时间倒序、可按模板过滤。"""
    import json
    from gylapi.api.rehab.forms.store import FormStore

    class _HistoryDB(_FakeDB):
        def __init__(self) -> None:
            super().__init__(draft=None, max_v=1)
            self.sessions = [
                {"session_id": 11, "patient_id": "P1", "visit_no": "V2", "stage": "mid",
                 "status": "open", "created_by": "刘春敏", "created_at": "2026-12-10 09:00:00"},
                {"session_id": 10, "patient_id": "P1", "visit_no": "V1", "stage": "initial",
                 "status": "open", "created_by": "刘春敏", "created_at": "2026-12-01 09:00:00"},
            ]
            self.records = {
                10: [{"record_id": 101, "session_id": 10, "template_id": 5, "values_json": json.dumps({"__stage": "initial"}),
                      "form_version": 2, "status": "submitted", "revision": 1, "updated_by": "刘春敏",
                      "created_at": "2026-12-01 09:00:00", "updated_at": "2026-12-01 10:00:00", "submitted_at": "2026-12-01 10:05:00",
                      "sheet_code": "NEURO01", "name": "神经评定"}],
                11: [{"record_id": 102, "session_id": 11, "template_id": 6, "values_json": json.dumps({"__stage": "mid"}),
                      "form_version": 1, "status": "draft", "revision": 1, "updated_by": "刘春敏",
                      "created_at": "2026-12-10 09:00:00", "updated_at": "2026-12-10 11:00:00", "submitted_at": None,
                      "sheet_code": "HEART01", "name": "心脏评定"}],
            }

        def query_all(self, sql, params=None):
            s = " ".join(sql.split())
            if "FROM rehab_form_session" in s:
                return list(self.sessions)
            if "FROM rehab_form_record" in s:
                return list(self.records.get(int(params[0]), []))
            return []

    db = _HistoryDB()
    store = FormStore(db)
    assert store.list_history("") == []
    all_items = store.list_history("P1")
    assert len(all_items) == 2
    # 按更新时间倒序：12-10 的会话在前
    assert all_items[0]["record_id"] == 102 and all_items[1]["record_id"] == 101
    assert all_items[0]["visit_no"] == "V2" and all_items[0]["session_stage"] == "mid"
    assert all_items[0]["values"] == {"__stage": "mid"}
    assert all_items[0]["form_version"] == 1
    only = store.list_history("P1", template_id=5)
    assert len(only) == 1 and only[0]["record_id"] == 101


def test_history_all_across_patients_with_limit() -> None:
    """全局历史：跨患者取记录，SQL LIMIT 参数化，字段结构与按患者一致（供列表/预览复用）。"""
    import json
    from gylapi.api.rehab.forms.store import FormStore

    class _AllHistoryDB(_FakeDB):
        def __init__(self) -> None:
            super().__init__(draft=None, max_v=1)
            self.last_params = None

        def query_all(self, sql, params=None):
            s = " ".join(sql.split())
            if "FROM rehab_form_record" in s and "LIMIT %s" in s:
                self.last_params = tuple(params or ())
                return [
                    {"record_id": 201, "session_id": 20, "template_id": 5,
                     "values_json": json.dumps({"f1": "A"}), "form_version": 2, "status": "submitted",
                     "revision": 1, "updated_by": "刘春敏", "created_at": "2026-12-11 09:00:00",
                     "updated_at": "2026-12-11 09:30:00", "submitted_at": "2026-12-11 09:30:00",
                     "patient_id": "P1", "visit_no": "V1", "session_stage": "mid",
                     "sheet_code": "NEURO01", "name": "神经评定"},
                    {"record_id": 202, "session_id": 21, "template_id": 6,
                     "values_json": json.dumps({"f2": "B"}), "form_version": 1, "status": "draft",
                     "revision": 2, "updated_by": "张医生", "created_at": "2026-12-12 08:00:00",
                     "updated_at": "2026-12-12 08:20:00", "submitted_at": None,
                     "patient_id": "P2", "visit_no": "V9", "session_stage": "initial",
                     "sheet_code": "HEART01", "name": "心脏评定"},
                ]
            return []

    db = _AllHistoryDB()
    store = FormStore(db)
    items = store.list_history_all(limit=50)
    assert len(items) == 2
    assert db.last_params == (50,), "LIMIT 必须参数化传入"
    assert {i["patient_id"] for i in items} == {"P1", "P2"}, "全局历史跨患者"
    assert items[0]["values"] == {"f1": "A"}, "values_json 应解析为对象"
    assert items[0]["session_stage"] == "mid" and items[0]["visit_no"] == "V1"
    assert items[0]["form_version"] == 2 and items[0]["status"] == "submitted"
    # 上限钳制：超过 200 收敛到 200
    store.list_history_all(limit=9999)
    assert db.last_params == (200,)
    # 非法/缺省回落到默认 100
    store.list_history_all(limit=0)
    assert db.last_params == (100,)


def test_preset_pref_roundtrip() -> None:
    """共享预设偏好：读 JSON 列解析；写走 ON DUPLICATE KEY 幂等 upsert。"""
    import json as _json
    from gylapi.api.rehab.forms.store import FormStore

    class _DB:
        def __init__(self, row):
            self.row = row
            self.cur = _FakeCursor()

        def query_one(self, sql, params=None):
            return self.row

        def transaction(self):
            cur = self.cur

            class _Ctx:
                def __enter__(self):
                    return cur

                def __exit__(self, *exc):
                    return False

            return _Ctx()

    data = {"berg": {"name": "Berg 平衡", "total": {"hint": "满分 56"}}}
    db = _DB({"data_json": _json.dumps(data, ensure_ascii=False)})
    store = FormStore(db)
    assert store.get_preset_pref("score_override", {}) == data
    assert store.get_preset_pref("favorite", []) == data
    out = store.save_preset_pref("score_override", data, "刘春敏")
    assert out == data
    sqls = [s for s, _ in db.cur.executed]
    assert any(s.startswith("INSERT INTO rehab_form_preset_pref") and "ON DUPLICATE KEY" in s for s in sqls)


def test_sign_record_requires_submitted() -> None:
    """签名留痕：草稿不可签名；已提交才能签并写审计。"""
    from gylapi.api.rehab.forms import schema as sc
    from gylapi.api.rehab.forms.store import FormError, FormStore

    class _SignDB:
        def __init__(self, status):
            self.status = status
            self.cur = _FakeCursor()
            self.row = {
                "record_id": 7, "session_id": 3, "template_id": 1,
                "values_json": "{}", "form_version": 1, "status": status,
                "revision": 1, "updated_by": "", "created_at": "2026-12-13 00:00:00",
                "updated_at": "2026-12-13 00:00:00", "submitted_at": None,
                "signed_at": None, "signed_by": "",
            }

        def query_one(self, sql, params=None):
            s = " ".join(sql.split())
            if "FROM rehab_form_record" in s:
                return dict(self.row)
            return None

        def transaction(self):
            cur = self.cur

            class _Ctx:
                def __enter__(self):
                    return cur

                def __exit__(self, *exc):
                    return False

            return _Ctx()

    store = FormStore(_SignDB(sc.RECORD_DRAFT))
    with pytest.raises(FormError):
        store.sign_record(7, "刘春敏")

    db2 = _SignDB(sc.RECORD_SUBMITTED)
    FormStore(db2).sign_record(7, "刘春敏")
    sqls = [s for s, _ in db2.cur.executed]
    assert any(s.startswith("UPDATE rehab_form_record") and "signed_at" in s for s in sqls)
    assert any(s.startswith("UPDATE rehab_form_session") and "status" in s for s in sqls)


def test_docx_to_log_recognizes_simple_record_table() -> None:
    """简单记录表：固定表头 + 空白行 → log 单据；复杂评估单不能被误判。"""
    from gylapi.api.rehab.forms.converter import docx_to_log
    from gylapi.api.rehab.forms.schema import SHEET_LOG, validate_template

    path = DOCX_DIR / "10器械训练评定记录表（治疗师）.docx"
    draft = docx_to_log(path)
    assert draft is not None
    sheet = draft["sheets"][0]
    assert sheet["sheet"]["kind"] == SHEET_LOG
    repeat = [block for block in sheet["blocks"] if block["kind"] == "repeat"]
    assert len(repeat) == 1
    assert repeat[0]["columns"] == ["日期", "治疗方案", "疗效评价", "备注", "治疗师签名"]
    assert repeat[0]["log_date"] is True
    assert repeat[0]["cells"][0]["parts"][0]["type"] == "date"
    assert validate_template(sheet)["sheet"]["kind"] == SHEET_LOG
    assert docx_to_log(DOCX_DIR / "1新神经康复评定记录单（治疗师）.docx") is None


def test_docx_to_log_splits_info_fields() -> None:
    """基本信息按标签拆成独立可编辑字段，不再是一整块 textarea。"""
    from gylapi.api.rehab.forms.converter import docx_to_log
    from gylapi.api.rehab.forms.schema import validate_template

    sheet = docx_to_log(DOCX_DIR / "10器械训练评定记录表（治疗师）.docx")["sheets"][0]
    validated = validate_template(sheet)
    info = [block for block in validated["blocks"] if block["kind"] == "table"][0]
    parts = [
        part for row in info["rows"] for cell in row["cells"]
        for part in cell["parts"]
    ]
    texts = [part for part in parts if part.get("type") == "text"]
    assert [part["label"] for part in texts] == ["科室", "姓名", "性别", "年龄", "住院号"]
    assert len({part["key"] for part in texts}) == 5
    assert all(part["input_width"] == "80px" for part in texts)
    areas = [part for part in parts if part.get("type") == "textarea"]
    assert [part["label"] for part in areas] == ["诊断", "存在的主要问题"]
    assert all(part["input_width"] == "100%" for part in areas)


def test_schema_preserves_log_date_flag() -> None:
    from gylapi.api.rehab.forms.schema import validate_template

    template = _minimal_template()
    template["blocks"].append({
        "kind": "repeat", "key": "r1", "columns": ["日期", "内容"], "min_rows": 3,
        "cells": [
            {"parts": [{"type": "date", "key": "d1", "label": "日期", "no_label": True, "options": []}]},
            {"parts": []},
        ],
        "log_date": True,
    })
    assert validate_template(template)["blocks"][-1]["log_date"] is True


def test_save_log_template_is_published_and_idempotent() -> None:
    """记录单始终已发布、版本固定 1；重复导入同 docx 只更新不新增。"""
    import json

    from gylapi.api.rehab.forms.converter import docx_to_log
    from gylapi.api.rehab.forms.schema import SHEET_LOG
    from gylapi.api.rehab.forms.store import FormStore

    sheet = docx_to_log(DOCX_DIR / "10器械训练评定记录表（治疗师）.docx")["sheets"][0]

    class _LogDB:
        def __init__(self, existing: dict | None) -> None:
            self.existing = existing
            self.cur = _FakeCursor()
            self.row = {
                "template_id": 55, "sheet_code": sheet["sheet"]["code"], "name": sheet["sheet"]["name"],
                "version": 1, "status": "published", "group_code": "rehab_forms", "source_hash": "h",
                "created_by": "刘春敏", "remark": "", "published_at": "2026-12-13 00:00:00",
                "created_at": "2026-12-13 00:00:00", "updated_at": "2026-12-13 00:00:00",
                "deleted": 0, "deleted_at": None, "deleted_by": "",
                "schema_json": json.dumps(sheet, ensure_ascii=False),
            }

        def query_one(self, sql, params=None):
            s = " ".join(sql.split())
            if "status = %s" in s and "ORDER BY version DESC" in s:
                return self.existing
            if s.startswith("SELECT template_id") and "FROM rehab_form_template" in s:
                return dict(self.row)
            return None

        def transaction(self):
            cur = self.cur

            class _Ctx:
                def __enter__(self):
                    return cur

                def __exit__(self, *exc):
                    return False

            return _Ctx()

    db = _LogDB({"template_id": 55, "version": 1})
    item = FormStore(db).save_log_template(sheet, "刘春敏", "h")
    assert item["status"] == "published" and item["version"] == 1 and item["kind"] == SHEET_LOG
    assert not any(s.startswith("INSERT INTO rehab_form_template") for s, _ in db.cur.executed)
    assert any(s.startswith("UPDATE rehab_form_template") for s, _ in db.cur.executed)

    db2 = _LogDB(None)
    FormStore(db2).save_log_template(sheet, "刘春敏", "h")
    inserts = [(s, p) for s, p in db2.cur.executed if s.startswith("INSERT INTO rehab_form_template")]
    assert len(inserts) == 1
    assert "published" in inserts[0][1]


def test_log_import_route_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GYL_FEATURE_REHAB", "true")
    assert "/rehab/forms/log/import" in _paths()
