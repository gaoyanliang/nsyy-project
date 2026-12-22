"""历次评估对比数据服务（R17，Phase 4，跨住院）。

同一患者（住院号 patient_id）跨多次住院（visit_no/visit_seq）的同类量表
（sheet_code）历次评定分数趋势。只读，不新增表、不改业务数据。

数据源：rehab_form_record（填写记录）+ rehab_form_template（schema/字段名）
       + rehab_form_session（visit_no）+ rehab_visit（visit_seq/入出院日期）。
底层复用 FormStore 的数据模型，但对比层直接 SQL 联表，按 form_version 解析字段，
保证旧记录字段名不串位。
"""

from __future__ import annotations

import json as _json
from typing import Any

from ....core.db import Database
from .. import clinical_config as cfg
from .rules import change_semantics, comparable_value, resolve_direction, to_float

_VALID_STATUS = ("submitted", "signed")


def _load(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return _json.loads(value)
    except (TypeError, ValueError):
        return default


_PERIOD_KEYS = ("initial", "mid", "final")
# 表单「评定时间」勾选行的中文标签（长词在前，避免初期/中期被短词抢先命中）
_PERIOD_TEXTS = (
    ("初期评定", "initial"), ("中期评定", "mid"), ("末期评定", "final"),
    ("初期", "initial"), ("中期", "mid"), ("末期", "final"),
)


def _normalize_period(period: Any, stage: Any, values: Any = None, schema: Any = None) -> str:
    """归一期别：DB period > session.stage > 表单「评定时间」勾选行。

    历史导入单据的 period/stage 可能都为空，期别实际勾在单据里的
    「初期评定 / 中期评定 / 末期评定」复选框（schema.sheet.period_fields），
    值可能为 True（前端）或 'initial'/'mid'/'final'（导入）或中文标签。
    这里兼容三种写法，避免对比页全部显示成「普通」。
    """
    p = str(period or "").strip()
    if p:
        return p
    s = str(stage or "")
    for key in _PERIOD_KEYS:
        if key in s:
            return key
    sheet = (schema or {}).get("sheet") or {}
    pf = sheet.get("period_fields") or {}
    vals = values if isinstance(values, dict) else {}
    if pf:
        # 先按字段 key 精确判定（前端写 True，导入写期别字符串）
        for code in _PERIOD_KEYS:
            key = str(pf.get(code) or "")
            if not key:
                continue
            v = vals.get(key)
            if v is True or (isinstance(v, str) and
                             (v.strip() == code or v.strip().lower() in _PERIOD_KEYS)):
                return code
        # 再兜底按中文标签匹配（Edit 保存可能直接写文案）
        for v in vals.values():
            if isinstance(v, str):
                for text, code in _PERIOD_TEXTS:
                    if v.strip() == text:
                        return code
    return ""


def _iter_parts(schema: dict[str, Any]):
    """兼容两种布局；同时给出同一单元格中字段前的文字（如『修饰：』）。"""
    for block in (schema or {}).get("blocks") or []:
        for part in block.get("parts") or []:
            yield part, ""
        for row in block.get("rows") or []:
            for cell in row.get("cells") or []:
                prefix = ""
                for part in cell.get("parts") or []:
                    if isinstance(part, dict) and part.get("t"):
                        prefix = str(part["t"]).strip()
                    yield part, prefix


def _all_fields(schema: dict[str, Any]) -> list[dict[str, Any]]:
    """从模板 schema 提取全部字段定义（含文本/勾选），供 detail 显示 label。"""
    fields: list[dict[str, Any]] = []
    seen: set[str] = set()
    for part, prefix in _iter_parts(schema):
        if not isinstance(part, dict) or "type" not in part:
            continue
        key = str(part.get("key") or "")
        if not key or key in seen:
            continue
        seen.add(key)
        label = str(part.get("label") or "")
        if not label or label in ("数值", "文本填空"):
            label = prefix.rstrip("：: ") or label or key
        fields.append({
            "key": key,
            "label": label,
            "type": str(part.get("type") or ""),
            "score_min": part.get("score_min"),
            "score_max": part.get("score_max"),
        })
    return fields


def _numeric_fields(schema: dict[str, Any]) -> list[dict[str, Any]]:
    """仅数值型字段（type ∈ number/score/computed），供趋势列对齐。"""
    return [f for f in _all_fields(schema) if f["type"] in cfg.COMPARABLE_FIELD_TYPES]


class ComparisonStore:
    """对比查询对象（只读，无状态）。"""

    def __init__(self, database: Database) -> None:
        self._db = database

    def overview(self, patient_id: str) -> dict[str, Any]:
        """按住院号返回患者所有就诊 + 每次住院的评定概况。

        性能：单次聚合 GROUP BY 拿全所有 visit 的两个计数，避免逐 visit 一次
        COUNT 的 N+1；session_count 也从相关子查询改为同一条 JOIN 聚合。
        结果契约不变（visits 每项仍含 session_count / assessment_count）。
        """
        pid = str(patient_id or "").strip()
        if not pid:
            return {"patient_id": pid, "visits": [], "scales": []}
        visits = self._db.query_all(
            "SELECT v.visit_id, v.visit_no, v.visit_seq, v.patient_name, v.dept_name, "
            "v.admit_date, v.discharge_date, v.diagnosis_admit "
            "FROM rehab_visit v WHERE v.patient_id=%s "
            "ORDER BY v.visit_seq ASC, v.admit_date ASC, v.visit_id DESC",
            (pid,),
        )
        # 该患者出现过的量表（sheet_code），供页面下拉
        scales = self._db.query_all(
            "SELECT DISTINCT t.sheet_code, t.name AS sheet_name "
            "FROM rehab_form_record r "
            "JOIN rehab_form_session s ON s.session_id=r.session_id "
            "JOIN rehab_form_template t ON t.template_id=r.template_id "
            "WHERE s.patient_id=%s AND r.status IN ('submitted','signed') "
            "ORDER BY t.sheet_code",
            (pid,),
        )
        # 一次聚合取全每次住院的会话数与有效评定单数（替代原逐 visit COUNT 的 N+1）
        counts = self._db.query_all(
            "SELECT s.visit_no, "
            "COUNT(DISTINCT s.session_id) AS session_count, "
            "COUNT(DISTINCT CASE WHEN r.status IN ('submitted','signed') "
            "THEN r.record_id END) AS assessment_count "
            "FROM rehab_form_session s "
            "LEFT JOIN rehab_form_record r ON r.session_id = s.session_id "
            "WHERE s.patient_id=%s GROUP BY s.visit_no",
            (pid,),
        )
        by_visit = {str(c["visit_no"]): c for c in counts}
        for v in visits:
            c = by_visit.get(str(v["visit_no"]), {})
            v["session_count"] = int(c.get("session_count") or 0)
            v["assessment_count"] = int(c.get("assessment_count") or 0)
        return {"patient_id": pid, "visits": visits, "scales": scales}

    def _effective_records(self, patient_id: str, sheet_code: str) -> list[dict[str, Any]]:
        """取该患者某量表的有效记录（每 session+period 仅最新 revision）。"""
        rows = self._db.query_all(
            "SELECT r.record_id, r.session_id, r.template_id, r.period, r.values_json, "
            "r.form_version, r.status, r.revision, r.submitted_at, r.updated_at, "
            "s.visit_no, s.stage, v.visit_seq, v.admit_date, v.discharge_date, "
            "t.sheet_code, t.name AS sheet_name, t.schema_json "
            "FROM rehab_form_record r "
            "JOIN rehab_form_session s ON s.session_id=r.session_id "
            "JOIN rehab_form_template t ON t.template_id=r.template_id "
            "LEFT JOIN rehab_visit v ON v.visit_no=s.visit_no AND v.patient_id=s.patient_id "
            "WHERE s.patient_id=%s AND t.sheet_code=%s "
            "AND r.status IN ('submitted','signed') "
            "ORDER BY s.visit_no, r.period, r.revision DESC",
            (str(patient_id), str(sheet_code)),
        )
        # 每组 (session_id, period) 只保留最新 revision。
        # period 可能为空（历史导入），此时用 stage 归一化的期别参与分组，
        # 否则初/中/末期会因 period 同为空而被误合并成一条。
        best: dict[tuple[Any, str], dict[str, Any]] = {}
        for row in rows:
            values = _load(row.get("values_json"), {}) or {}
            schema = _load(row.get("schema_json"), {})
            period = _normalize_period(row.get("period"), row.get("stage"), values, schema)
            row["period"] = period
            key = (row["session_id"], period)
            if key not in best:
                best[key] = row
        return list(best.values())

    def timeline(self, patient_id: str, sheet_code: str) -> dict[str, Any]:
        """同一量表跨住院的趋势：按 visit_seq→period→时间排序，逐点带数值与 Δ。"""
        records = self._effective_records(patient_id, sheet_code)
        if not records:
            return {
                "patient_id": str(patient_id), "sheet_code": str(sheet_code),
                "fields": [], "points": [], "total": 0,
            }

        # 以第一条记录的 schema 定字段集（同一 sheet_code 版式稳定；个别版本多出的字段按 key 并集）
        field_map: dict[str, dict[str, Any]] = {}
        for rec in records:
            schema = _load(rec.get("schema_json"), {})
            for f in _numeric_fields(schema):
                item = dict(f)
                item["direction"] = resolve_direction(
                    rec.get("sheet_name") or sheet_code, f["key"], f["label"]
                )
                field_map.setdefault(f["key"], item)
        fields = sorted(field_map.values(), key=lambda f: f["key"])

        # 排序：住院次数 → 期别(initial<mid<final) → 提交时间
        def sort_key(rec: dict[str, Any]) -> tuple:
            seq = rec.get("visit_seq") or 0
            try:
                seq = int(seq)
            except (TypeError, ValueError):
                seq = 0
            phase_rank = cfg.PHASE_RANK.get(str(rec.get("period") or ""), 0)
            return (seq, phase_rank, str(rec.get("submitted_at") or rec.get("updated_at") or ""), int(rec["record_id"]))

        records.sort(key=sort_key)

        points: list[dict[str, Any]] = []
        prev_values: dict[str, float] = {}
        for rec in records:
            values = _load(rec.get("values_json"), {}) or {}
            numeric: dict[str, Any] = {}
            delta: dict[str, Any] = {}
            for f in fields:
                key = f["key"]
                val = values.get(key)
                num = to_float(val) if comparable_value(val) else None
                numeric[key] = {
                    "value": num,
                    "raw": val if not comparable_value(val) else None,
                }
                if num is not None and key in prev_values:
                    delta[key] = round(num - prev_values[key], 4)
                else:
                    delta[key] = None
                if num is not None:
                    prev_values[key] = num
            semantics = {
                key: change_semantics(
                    field_map.get(key, {}).get("direction", cfg.DIRECTION_NEUTRAL), dv
                )
                for key, dv in delta.items()
            }
            points.append({
                "record_id": rec["record_id"],
                "visit_no": rec["visit_no"],
                "visit_seq": rec.get("visit_seq") or 0,
                "period": str(rec.get("period") or ""),
                "stage": rec.get("stage") or "",
                "admit_date": rec.get("admit_date"),
                "discharge_date": rec.get("discharge_date"),
                "form_version": rec["form_version"],
                "revision": rec["revision"],
                "status": rec["status"],
                "submitted_at": rec.get("submitted_at") or rec.get("updated_at"),
                "sheet_name": rec.get("sheet_name") or "",
                "numeric": numeric,
                "delta": delta,
                "delta_semantics": semantics,
            })
        return {
            "patient_id": str(patient_id),
            "sheet_code": str(sheet_code),
            "sheet_name": records[0].get("sheet_name") or "",
            "fields": fields,
            "points": points,
            "total": len(points),
        }

    def detail(self, record_id: int) -> dict[str, Any] | None:
        """单条记录全字段（数值+文本），供并列原文查看。"""
        row = self._db.query_one(
            "SELECT r.record_id, r.session_id, r.template_id, r.period, r.values_json, "
            "r.form_version, r.status, r.revision, r.submitted_at, r.updated_at, r.updated_by, "
            "s.patient_id, s.visit_no, s.stage, v.visit_seq, t.sheet_code, t.name AS sheet_name, t.schema_json "
            "FROM rehab_form_record r "
            "JOIN rehab_form_session s ON s.session_id=r.session_id "
            "JOIN rehab_form_template t ON t.template_id=r.template_id "
            "LEFT JOIN rehab_visit v ON v.visit_no=s.visit_no AND v.patient_id=s.patient_id "
            "WHERE r.record_id=%s",
            (int(record_id),),
        )
        if not row:
            return None
        values = _load(row.get("values_json"), {}) or {}
        schema = _load(row.get("schema_json"), {})
        all_fields = {f["key"]: f for f in _all_fields(schema)}
        items: list[dict[str, Any]] = []
        for key, val in values.items():
            f = all_fields.get(key, {})
            num = to_float(val) if comparable_value(val) else None
            items.append({
                "key": key,
                "label": f.get("label") or key,
                "type": f.get("type") or "",
                "raw": val,
                "numeric": num,
            })
        items.sort(key=lambda x: x["key"])
        return {
            "record_id": row["record_id"],
            "patient_id": row["patient_id"],
            "visit_no": row["visit_no"],
            "visit_seq": row.get("visit_seq") or 0,
            "period": _normalize_period(row.get("period"), row.get("stage"), values, schema),
            "sheet_code": row["sheet_code"],
            "sheet_name": row["sheet_name"],
            "form_version": row["form_version"],
            "revision": row["revision"],
            "status": row["status"],
            "submitted_at": row.get("submitted_at") or row.get("updated_at"),
            "updated_by": row.get("updated_by"),
            "items": items,
        }
