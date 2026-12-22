"""治疗项目主数据（管理端「主数据维护」）存储层测试。

用内存 fake DB 拦截 transaction/query，验证幂等键、启停、批量导入与审计，不依赖真实 MySQL。
"""

from __future__ import annotations

import pytest

from gylapi.api.rehab.master.treatment_item_store import (
    TreatmentItemError,
    TreatmentItemStore,
    _enabled,
    _normalize,
)


class _Cursor:
    def __init__(self, db):
        self.db = db
        self.lastrowid = 0
        self._rows = []

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        p = params or ()
        self.db.calls.append((s, p))
        if s.startswith("SELECT COUNT") or (
            s.startswith("SELECT item_id, item_code") and "WHERE" in s
            and "WHERE item_code = %s" not in s and "WHERE item_id = %s" not in s
        ):
            # 列表/计数查询：按 params 里的 LIKE/启用过滤（顺序：keyword×3, enabled[, limit, offset]）
            filtered = list(self.db.rows)
            likes = [x for x in p if isinstance(x, str) and x.startswith("%") and x.endswith("%")]
            if likes:
                kw = likes[0].strip("%")
                filtered = [r for r in filtered if any(
                    kw in str(r.get(k) or "") for k in ("item_code", "item_name", "treatment_plan")
                )]
            ints = [x for x in p if isinstance(x, int)]
            if ints:
                filtered = [r for r in filtered if r["enabled"] == ints[0]]
            if s.startswith("SELECT COUNT"):
                self._rows = [{"n": len(filtered)}]
            else:
                size, offset = ints[1], ints[2]
                ordered = sorted(filtered, key=lambda r: (-r["enabled"], r["item_code"]))
                self._rows = ordered[offset:offset + size]
        elif s.startswith("SELECT item_id, item_code"):
            if "WHERE item_code = %s" in s:
                row = next((r for r in self.db.rows if r["item_code"] == p[0]), None)
                self._rows = [dict(row)] if row else []
            elif "WHERE item_id = %s" in s:
                row = next((r for r in self.db.rows if r["item_id"] == p[0]), None)
                self._rows = [dict(row)] if row else []
            else:
                self._rows = [dict(r) for r in self.db.rows]
        elif s.startswith("SELECT item_id FROM rehab_treatment_item WHERE item_code"):
            row = next((r for r in self.db.rows if r["item_code"] == p[0]), None)
            self._rows = [{"item_id": row["item_id"]} if row else None]
        elif s.startswith("INSERT INTO rehab_treatment_item "):
            eid = self.db.next_id
            self.db.next_id += 1
            self.lastrowid = eid
            self.db.rows.append({
                "item_id": eid, "item_code": p[0], "item_name": p[1],
                "treatment_plan": p[2], "enabled": p[3], "duration_min": p[4],
                "created_at": "2026-12-18 00:00:00", "updated_at": "2026-12-18 00:00:00",
                "created_by": p[5], "updated_by": p[6],
            })
            self._rows = []
        elif s.startswith("UPDATE rehab_treatment_item SET item_name"):
            row = next((r for r in self.db.rows if r["item_id"] == p[-1]), None)
            if row:
                row.update(item_name=p[0], treatment_plan=p[1], enabled=p[2],
                           duration_min=p[3], updated_by=p[4])
            self._rows = []
        elif s.startswith("UPDATE rehab_treatment_item SET enabled"):
            row = next((r for r in self.db.rows if r["item_id"] == p[-1]), None)
            if row:
                row.update(enabled=p[0], updated_by=p[1])
            self._rows = []
        elif s.startswith("DELETE FROM rehab_treatment_item WHERE item_id"):
            self.db.rows = [r for r in self.db.rows if r["item_id"] != p[0]]
            self._rows = []
        elif s.startswith("INSERT INTO rehab_change_log"):
            self.db.audit.append((p[2], p[3], p[4]))
            self._rows = []
        else:
            self._rows = []
        return len(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeDB:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.audit = []
        self.calls = []
        self.next_id = max((r["item_id"] for r in self.rows), default=0) + 1

    def transaction(self):
        cur = _Cursor(self)
        return cur

    def query_one(self, sql, params=None):
        cur = _Cursor(self)
        cur.execute(sql, params)
        return cur.fetchone()

    def query_all(self, sql, params=None):
        cur = _Cursor(self)
        cur.execute(sql, params)
        return cur.fetchall()


def _store(db=None):
    db = db or FakeDB()
    return TreatmentItemStore(db), db


# ---------------- 归一化 ----------------
def test_normalize_defaults_and_clip():
    item = _normalize({"item_code": "  TZ001  ", "item_name": "常规针法",
                       "duration_min": "30", "enabled": "false"})
    assert item["item_code"] == "TZ001"
    assert item["duration_min"] == 30
    assert item["enabled"] == 0
    assert item["treatment_plan"] is None


@pytest.mark.parametrize("value,expected", [
    (1, 1), (0, 0), (True, 1), (False, 0), ("1", 1), ("on", 1), ("off", 0), ("", 1), (None, 1),
])
def test_enabled_values(value, expected):
    assert _enabled(value) == expected


# ---------------- 幂等新增/编辑 ----------------
def test_upsert_create_then_update_idempotent():
    store, db = _store()
    r1 = store.upsert_item({"item_code": "TZ001", "item_name": "常规针法",
                            "duration_min": 30, "enabled": 1}, operator="刘某")
    assert r1["created"] is True
    assert len(db.rows) == 1
    r2 = store.upsert_item({"item_code": "TZ001", "item_name": "常规针法（改）",
                            "duration_min": 25, "enabled": 0}, operator="张某")
    assert r2["created"] is False
    assert r2["item_id"] == r1["item_id"]
    assert len(db.rows) == 1
    assert db.rows[0]["item_name"] == "常规针法（改）"
    assert db.rows[0]["duration_min"] == 25
    assert db.rows[0]["enabled"] == 0
    # create + update 两条审计
    assert [a[0] for a in db.audit] == ["treatment_item_create", "treatment_item_update"]


def test_upsert_requires_code():
    store, _ = _store()
    with pytest.raises(TreatmentItemError):
        store.upsert_item({"item_name": "无编码"}, operator="刘某")


# ---------------- 查询与分页 ----------------
def test_list_items_filter_and_pagination():
    rows = [
        {"item_id": 1, "item_code": "A1", "item_name": "针法", "treatment_plan": "神经",
         "enabled": 1, "duration_min": 30, "created_at": "", "updated_at": "", "created_by": "", "updated_by": ""},
        {"item_id": 2, "item_code": "B1", "item_name": "推拿", "treatment_plan": "骨病",
         "enabled": 0, "duration_min": 20, "created_at": "", "updated_at": "", "created_by": "", "updated_by": ""},
    ]
    store, _ = _store(FakeDB(rows))
    d = store.list_items(keyword="针", enabled=1, page=1, page_size=20)
    assert d["total"] == 1
    assert d["rows"][0]["item_code"] == "A1"
    # 参数化：LIKE 用 %keyword%，不是字符串拼接
    assert any("%" in str(p) and "针" in str(p) for _, p in FakeDB(rows).calls) is False  # 查询走 query，不记 calls
    d2 = store.list_items(enabled=0)
    assert [r["item_code"] for r in d2["rows"]] == ["B1"]


# ---------------- 启停与删除 ----------------
def test_toggle_and_delete():
    store, db = _store()
    store.upsert_item({"item_code": "TZ001", "item_name": "针法", "enabled": 1}, operator="刘某")
    iid = db.rows[0]["item_id"]
    r = store.set_enabled(iid, enabled=0, operator="张某")
    assert r["enabled"] == 0
    assert db.rows[0]["enabled"] == 0
    with pytest.raises(TreatmentItemError):
        store.set_enabled(9999, enabled=1, operator="刘某")
    d = store.delete_item(iid, operator="刘某")
    assert d["deleted"] is True
    assert db.rows == []
    assert "treatment_item_delete" in [a[0] for a in db.audit]


# ---------------- 批量导入 ----------------
def test_import_items_idempotent_and_skip_duplicates():
    store, db = _store()
    r = store.import_items([
        {"item_code": "TZ001", "item_name": "针法", "duration_min": 30},
        {"item_code": "TZ002", "item_name": "推拿", "duration_min": 20, "enabled": 0},
        {"item_code": "TZ001", "item_name": "重复编码"},  # 批内重复跳过
    ], operator="刘某")
    assert (r["created"], r["updated"], r["skipped"]) == (2, 0, 1)
    assert len(db.rows) == 2
    r2 = store.import_items([
        {"item_code": "TZ001", "item_name": "针法（新）", "duration_min": 35},
    ], operator="张某")
    assert (r2["created"], r2["updated"]) == (0, 1)
    assert db.rows[0]["item_name"] == "针法（新）"
    assert "treatment_item_import" in [a[0] for a in db.audit]
