"""discharge_risk 域业务逻辑。

逐字搬自旧 ``gylmodules/discharge_risk/dr_router.py`` 的辅助函数与流程，
数据库/Redis 访问通过本包 database / redis_store 注入，保证评分与响应契约一致。
"""

from __future__ import annotations

import io
import json as jsonlib
from datetime import date, datetime
from typing import Any

from pydantic import ValidationError

from .crud import (
    import_many,
    query_patient_detail,
    query_patients,
    rescore_by_range,
    rescore_one,
    update_patient_fields,
)
from .schemas import PatientImportItem, PatientUpdateItem

MAX_FILE_SIZE = 50 * 1024 * 1024


def clean_cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, date):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, bool):
        return "是" if v else "否"
    if isinstance(v, (int, float)):
        f = float(v)
        if f.is_integer():
            return str(int(f))
        return repr(f)
    try:
        return str(v).strip()
    except Exception:
        return ""


def parse_xlsx(content: bytes) -> list[dict]:
    from openpyxl import load_workbook

    if not content.startswith(b"PK\x03\x04"):
        raise ValueError(
            "文件格式错误：这不是有效的 .xlsx 文件。如果您原本是 .xls 或 .csv，"
            "请在 Excel 中“另存为” .xlsx 格式后再上传。"
        )
    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as e:
        err_msg = str(e).encode("utf-8", errors="replace").decode("utf-8")
        raise ValueError(f"Excel 解析失败，文件可能已损坏或包含特殊字符: {err_msg}") from e

    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        raise ValueError("Excel 内容为空")

    header_idx = 0
    for i, row in enumerate(rows):
        if any(c is not None and str(c).strip() for c in row):
            header_idx = i
            break

    headers = [str(c).strip() if c is not None else "" for c in rows[header_idx]]
    if "bingrenzyid" not in headers and "病人住院标识" not in headers:
        raise ValueError("Excel 缺少 bingrenzyid 或 病人住院标识 列")

    items = []
    for r in rows[header_idx + 1:]:
        if not any(c is not None and str(c).strip() for c in r):
            continue
        d = {}
        for j, h in enumerate(headers):
            if not h:
                continue
            d[h] = clean_cell(r[j] if j < len(r) else None)
        if not d.get("bingrenzyid") and d.get("病人住院标识"):
            d["bingrenzyid"] = d["病人住院标识"]
        if not d.get("bingrenzyid"):
            continue
        items.append(d)
    return items


def parse_items(items: list[dict], start_row: int = 1) -> tuple[list[dict], list[dict]]:
    parsed, failures = [], []
    for i, it in enumerate(items):
        try:
            parsed.append(PatientImportItem(**it).model_dump())
        except ValidationError as e:
            failures.append({
                "row": i + start_row,
                "error": str(e)[:300],
                "bingrenzyid": str(it.get("bingrenzyid") or it.get("病人住院标识") or "")[:64],
            })
    return parsed, failures


def parse_import_content(content: bytes, filename: str) -> list[dict]:
    name = (filename or "").lower()
    if name.endswith(".xlsx") or name.endswith(".xlsm"):
        return parse_xlsx(content)
    if name.endswith(".xls"):
        raise ValueError("不支持 .xls 旧格式，请另存为 .xlsx")
    if name.endswith(".json"):
        try:
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                text = content.decode("gbk")
            raw = jsonlib.loads(text)
        except Exception as e:
            raise ValueError(f"JSON 解析失败: {e}") from e
        if not isinstance(raw, list):
            raise ValueError("JSON 根节点必须是数组")
        return raw
    raise ValueError("仅支持 .xlsx / .json")


def parse_date(value: str | None) -> datetime | None:
    return datetime.strptime(value, "%Y-%m-%d") if value else None


def parse_date_end(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d").replace(hour=23, minute=59, second=59)


def patient_row(r: Any) -> dict:
    return {
        "id": r.id,
        "bingrenzyid": r.bingrenzyid,
        "admission_no": r.admission_no,
        "patient_name": r.patient_name,
        "age_text": r.age_text,
        "discharge_date": r.discharge_date.strftime("%Y-%m-%d %H:%M:%S") if r.discharge_date else None,
        "discharge_dept": r.discharge_dept,
        "stay_days": r.stay_days,
        "discharge_type": r.discharge_type,
        "total_score": float(r.total_score or 0),
        "risk_level": r.risk_level,
        "risk_color": r.risk_color,
        "is_direct_upgrade": r.is_direct_upgrade,
        "upgrade_reason": r.upgrade_reason,
        "data_integrity": r.data_integrity,
    }


def do_import(db: Any, raw_items: list[dict], start_row: int) -> dict:
    parsed, failures = parse_items(raw_items, start_row=start_row)
    if not parsed:
        return {
            "total": len(raw_items), "success": 0, "failed": len(failures),
            "failures": failures, "score_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    result = import_many(db, parsed)
    result["total"] = len(raw_items)
    result["failed"] += len(failures)
    result["failures"] = failures + result["failures"]
    return result


def build_patient_update(payload: dict) -> tuple[dict, PatientUpdateItem]:
    parsed = PatientUpdateItem(**payload)
    return parsed.model_dump(exclude_unset=True), parsed


def daily_statistics(db: Any, date_start: str, date_end: str,
                     dept: str | None, discharge_type: str | None, keyword: str | None) -> dict:
    """逐字搬自旧 daily_statistics 的聚合逻辑（去掉 flask/redis 胶水）。"""
    from sqlalchemy import func

    from .config import RISK_KEY
    from .models import DischargedPatient

    start = datetime.strptime(date_start, "%Y-%m-%d")
    end = parse_date_end(date_end)

    base = db.query(DischargedPatient).filter(
        DischargedPatient.discharge_date >= start,
        DischargedPatient.discharge_date <= end,
    )
    if dept:
        base = base.filter(DischargedPatient.discharge_dept.like(f"%{dept}%"))
    if discharge_type:
        base = base.filter(DischargedPatient.discharge_type == discharge_type)
    if keyword:
        kw = f"%{keyword}%"
        base = base.filter(
            (DischargedPatient.patient_name.like(kw))
            | (DischargedPatient.admission_no.like(kw))
            | (DischargedPatient.bingrenzyid.like(kw))
        )

    total = base.count()
    direct_count = base.filter(DischargedPatient.is_direct_upgrade == 1).count()

    level_rows = base.with_entities(
        DischargedPatient.risk_level, func.count(DischargedPatient.id)
    ).group_by(DischargedPatient.risk_level).all()
    risk_distribution = {"low": 0, "medium": 0, "high": 0, "critical": 0}
    for lv, c in level_rows:
        if lv in RISK_KEY:
            risk_distribution[RISK_KEY[lv]] = c

    type_rows = base.with_entities(
        DischargedPatient.discharge_type, func.count(DischargedPatient.id)
    ).group_by(DischargedPatient.discharge_type).all()
    type_distribution = {(t or "其他"): c for t, c in type_rows}

    dept_rows = base.with_entities(
        DischargedPatient.discharge_dept, func.count(DischargedPatient.id)
    ).group_by(DischargedPatient.discharge_dept).order_by(
        func.count(DischargedPatient.id).desc()
    ).limit(20).all()

    dept_distribution = []
    for d, c in dept_rows:
        high = base.filter(
            DischargedPatient.discharge_dept == d,
            DischargedPatient.risk_level.in_(["高风险", "极高风险"]),
        ).count()
        dept_distribution.append({"dept": d, "total": c, "high_and_above": high})

    return {
        "total_discharged": total,
        "risk_distribution": risk_distribution,
        "direct_upgrade_count": direct_count,
        "discharge_type_distribution": type_distribution,
        "dept_distribution": dept_distribution,
    }
