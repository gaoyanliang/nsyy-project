"""历次评估对比（R17）数据层测试：跨住院排序、Δ、数值提取、revision 去重。

用轻量 fake DB 拦截 query_all/query_one，不依赖真实 MySQL。
"""

from __future__ import annotations

import json

from gylapi.api.rehab import clinical_config as cfg
from gylapi.api.rehab.record.comparison import ComparisonStore
from gylapi.api.rehab.record.rules import change_semantics, resolve_direction

SCHEMA = {
    "sheet": {"code": "berg_scale", "name": "Berg平衡量表", "kind": "assessment"},
    "blocks": [{
        "kind": "table",
        "parts": [
            {"type": "number", "key": "berg.total", "label": "总分", "score_min": 0, "score_max": 56},
            {"type": "score", "key": "berg.item1", "label": "条目1"},
            {"type": "text", "key": "berg.note", "label": "备注"},
        ],
    }],
}


def _record(rid, visit, seq, period, rev, values, version=1, submitted="2026-01-01 10:00:00", status="signed"):
    return {
        "record_id": rid, "session_id": 100 + rid, "template_id": 5, "period": period,
        "values_json": json.dumps(values, ensure_ascii=False), "form_version": version,
        "status": status, "revision": rev, "submitted_at": submitted, "updated_at": submitted,
        "visit_no": visit, "stage": "", "visit_seq": seq,
        "admit_date": submitted[:10], "discharge_date": None,
        "sheet_code": "berg_scale", "sheet_name": "Berg平衡量表",
        "schema_json": json.dumps(SCHEMA, ensure_ascii=False),
    }


class FakeDB:
    """按 SQL 关键字返回预置数据。"""

    def __init__(self, records):
        self.records = records

    def query_all(self, sql, params=None):
        if "FROM rehab_form_record r" in sql and "GROUP BY" not in sql:
            if "t.sheet_code" in sql and "DISTINCT" in sql:
                return [{"sheet_code": "berg_scale", "sheet_name": "Berg平衡量表"}]
            # 模拟 SQL 的 ORDER BY s.visit_no, r.period, r.revision DESC
            return sorted(
                self.records,
                key=lambda r: (r["visit_no"], r["period"], -r["revision"]),
            )
        if "FROM rehab_visit" in sql:
            return []
        return []

    def query_one(self, sql, params=None):
        if "SELECT COUNT" in sql:
            return {"n": 0}
        if "WHERE r.record_id" in sql:
            rid = params[0]
            for rec in self.records:
                if rec["record_id"] == rid:
                    return {**rec, "patient_id": "P001", "updated_by": "评估师"}
        return None


def test_timeline_cross_visit_order_and_delta():
    # 三次住院 + 同一住院内初期/中期，故意乱序放入，验证排序为 visit_seq→period→time
    records = [
        _record(4, "V3", 3, "", 1, {"berg.total": 48, "berg.item1": 3, "berg.note": "良好"},
                submitted="2026-03-01 09:00:00"),
        _record(2, "V1", 1, "mid", 1, {"berg.total": 32, "berg.item1": 2},
                submitted="2026-01-20 09:00:00"),
        _record(1, "V1", 1, "initial", 1, {"berg.total": 20, "berg.item1": 1},
                submitted="2026-01-10 09:00:00"),
        _record(3, "V2", 2, "initial", 1, {"berg.total": 40, "berg.item1": 3},
                version=2, submitted="2026-02-10 09:00:00"),
    ]
    store = ComparisonStore(FakeDB(records))
    data = store.timeline("P001", "berg_scale")

    assert data["total"] == 4
    # 顺序：住院1初期 → 住院1中期 → 住院2 → 住院3
    assert [p["record_id"] for p in data["points"]] == [1, 2, 3, 4]
    # Δ：首个为 None，其余为较上次差值
    assert data["points"][0]["delta"]["berg.total"] is None
    assert data["points"][1]["delta"]["berg.total"] == 12
    assert data["points"][2]["delta"]["berg.total"] == 8
    assert data["points"][3]["delta"]["berg.total"] == 8
    # 期别标签与住院次数
    assert [p["period"] for p in data["points"]] == ["initial", "mid", "initial", ""]
    assert [p["visit_seq"] for p in data["points"]] == [1, 1, 2, 3]
    # 数值字段只含 number/score/computed，不含 text
    keys = {f["key"] for f in data["fields"]}
    assert keys == {"berg.total", "berg.item1"}
    assert "berg.note" not in keys


def test_timeline_latest_revision_only():
    # 同 session+period 有 rev1/rev2，只应取最新 rev2（值 38）
    records = [
        _record(1, "V1", 1, "initial", 1, {"berg.total": 20}, submitted="2026-01-10 09:00:00"),
        _record(1, "V1", 1, "initial", 2, {"berg.total": 38}, submitted="2026-01-12 09:00:00"),
    ]
    store = ComparisonStore(FakeDB(records))
    data = store.timeline("P001", "berg_scale")
    assert data["total"] == 1
    assert data["points"][0]["numeric"]["berg.total"]["value"] == 38


def test_timeline_excludes_draft():
    records = [
        _record(1, "V1", 1, "initial", 1, {"berg.total": 20}, status="draft"),
        _record(2, "V2", 2, "initial", 1, {"berg.total": 30}, status="signed"),
    ]
    class _DB(FakeDB):
        def query_all(self, sql, params=None):
            # 模拟 SQL 层已过滤 status（真实 SQL 有 WHERE r.status IN）
            signed = [r for r in self.records if r["status"] in ("submitted", "signed")]
            return signed
    store = ComparisonStore(_DB(records))
    data = store.timeline("P001", "berg_scale")
    assert data["total"] == 1
    assert data["points"][0]["record_id"] == 2


def test_detail_full_fields():
    records = [_record(1, "V1", 1, "initial", 1, {"berg.total": 20, "berg.note": "一般"})]
    store = ComparisonStore(FakeDB(records))
    d = store.detail(1)
    assert d["patient_id"] == "P001"
    by_key = {i["key"]: i for i in d["items"]}
    assert by_key["berg.total"]["numeric"] == 20.0
    assert by_key["berg.note"]["numeric"] is None
    assert by_key["berg.note"]["label"] == "备注"


def test_overview_no_n_plus_one():
    """overview 必须是固定次数查询，不能对每个 visit 再发一次 COUNT。"""
    class SpyDB:
        def __init__(self):
            self.all_sql = []
            self.one_sql = []

        def query_all(self, sql, params=None):
            self.all_sql.append(sql)
            if "FROM rehab_visit" in sql:
                return [
                    {"visit_id": i, "visit_no": f"V{i}", "visit_seq": i,
                     "patient_name": "张三", "dept_name": "神内", "admit_date": "2026-01-01",
                     "discharge_date": None, "diagnosis_admit": "脑梗"}
                    for i in (1, 2, 3, 4, 5)
                ]
            if "DISTINCT t.sheet_code" in sql:
                return [{"sheet_code": "berg_scale", "sheet_name": "Berg平衡量表"}]
            if "GROUP BY s.visit_no" in sql:
                return [
                    {"visit_no": f"V{i}", "session_count": i + 1, "assessment_count": i}
                    for i in (1, 2, 3, 4, 5)
                ]
            return []

        def query_one(self, sql, params=None):
            self.one_sql.append(sql)
            return None

    db = SpyDB()
    data = ComparisonStore(db).overview("P001")
    # visits + scales + counts 共 3 次 query_all，且没有任何逐条 query_one
    assert len(db.all_sql) == 3, db.all_sql
    assert db.one_sql == [], db.one_sql
    assert len(data["visits"]) == 5
    assert data["visits"][0]["assessment_count"] == 1
    assert data["visits"][4]["session_count"] == 6
    assert data["scales"][0]["sheet_code"] == "berg_scale"


# ---- R17 变化卡片：方向解析与语义 ----

def test_resolve_direction_field_over_sheet_and_unknown_is_neutral():
    # 量表级：Barthel 高分好、Ashworth 低分好
    assert resolve_direction("Barthel指数评定单", "barthel.total", "总分") == cfg.DIRECTION_HIGHER
    assert resolve_direction("改良Ashworth痉挛评定", "ashworth.score", "痉挛") == cfg.DIRECTION_LOWER
    # 字段级精确匹配优先于量表默认（Barthel 单里出现疼痛字段仍按低分好）
    assert resolve_direction("Barthel指数评定单", "pain.vas", "疼痛") == cfg.DIRECTION_LOWER
    # 未命中一律中性：宁可不判，不猜好坏
    assert resolve_direction("某未知康复评定单", "custom.f01", "条目1") == cfg.DIRECTION_NEUTRAL
    assert resolve_direction("", "", "") == cfg.DIRECTION_NEUTRAL


def test_change_semantics_by_direction():
    # 高分好：升=改善，降=需关注
    up = change_semantics(cfg.DIRECTION_HIGHER, 5)
    assert (up["semantics"], up["label"], up["arrow"], up["tone"]) == ("better", "改善", "↑", "good")
    down = change_semantics(cfg.DIRECTION_HIGHER, -5)
    assert (down["semantics"], down["label"], down["arrow"], down["tone"]) == ("worse", "需关注", "↓", "bad")
    # 低分好：降=改善，升=需关注（箭头仍跟随数值方向，语义独立）
    low_down = change_semantics(cfg.DIRECTION_LOWER, -3)
    assert (low_down["semantics"], low_down["label"], low_down["arrow"], low_down["tone"]) == ("better", "改善", "↓", "good")
    low_up = change_semantics(cfg.DIRECTION_LOWER, 3)
    assert (low_up["semantics"], low_up["label"], low_up["arrow"], low_up["tone"]) == ("worse", "需关注", "↑", "bad")


def test_change_semantics_neutral_flat_unknown():
    # 未配置：只显示数值方向，不标好坏
    neutral = change_semantics(cfg.DIRECTION_NEUTRAL, -2)
    assert (neutral["semantics"], neutral["label"], neutral["arrow"], neutral["tone"]) == ("neutral", "变化", "↓", "muted")
    flat = change_semantics(cfg.DIRECTION_HIGHER, 0)
    assert (flat["semantics"], flat["label"], flat["arrow"]) == ("flat", "持平", "→")
    unknown = change_semantics(cfg.DIRECTION_HIGHER, None)
    assert (unknown["semantics"], unknown["label"], unknown["arrow"]) == ("unknown", "无可比", "·")
    # 非法/NULL 方向统一按中性处理，绝不误判
    assert change_semantics("bogus", 1)["semantics"] == "neutral"


def test_timeline_carries_direction_and_semantics():
    records = [
        _record(1, "V1", 1, "initial", 1, {"berg.total": 20}),
        _record(2, "V2", 2, "initial", 1, {"berg.total": 30}),
    ]
    data = ComparisonStore(FakeDB(records)).timeline("P001", "berg_scale")
    total = next(f for f in data["fields"] if f["key"] == "berg.total")
    # Berg 平衡量表命中内置白名单 → 高分越好
    assert total["direction"] == cfg.DIRECTION_HIGHER
    # 首个点无前值 → 无可比，不猜测
    assert data["points"][0]["delta_semantics"]["berg.total"]["semantics"] == "unknown"
    s = data["points"][1]["delta_semantics"]["berg.total"]
    assert (s["semantics"], s["label"], s["arrow"], s["delta"]) == ("better", "改善", "↑", 10)


def test_period_falls_back_to_form_assess_time_checkboxes():
    """历史单 period/stage 皆空时，期别应来自单据里的「评定时间」勾选行。"""
    p_schema = {
        "sheet": {"code": "barthel", "name": "Barthel指数评定单", "kind": "assessment",
                  "period_mode": "assess_time",
                  "period_fields": {"initial": "f_init", "mid": "f_mid", "final": "f_final"}},
        "blocks": [{"parts": [{"type": "number", "key": "barthel.total", "label": "总分"}]}],
    }

    def rec(rid, vals):
        r = _record(rid, "V1", 1, "", 1, vals)
        r["stage"] = ""
        r["sheet_code"] = "barthel"
        r["sheet_name"] = "Barthel指数评定单"
        r["schema_json"] = json.dumps(p_schema, ensure_ascii=False)
        return r

    # 三种历史写法：布尔 True / 期别字符串 / 中文标签
    records = [
        rec(1, {"f_init": True, "barthel.total": 20}),
        rec(2, {"f_mid": "mid", "barthel.total": 30}),
        rec(3, {"f_final": "末期评定", "barthel.total": 40}),
    ]
    store = ComparisonStore(FakeDB(records))
    data = store.timeline("P001", "barthel")
    assert [p["period"] for p in data["points"]] == ["initial", "mid", "final"]
    assert [p["record_id"] for p in data["points"]] == [1, 2, 3]
    assert store.detail(2)["period"] == "mid"
