"""API 调用费用查询：仅管理员可查看，可按用户/公司/时间筛选。"""
import json
import logging
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from ..database import db
from ..services.usage_service import usage_summary
from .deps import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/usage", tags=["费用统计"])


def _require_admin(current_user: dict) -> None:
    if not current_user.get("is_admin"):
        raise HTTPException(status_code=403, detail="仅管理员可查看费用统计")


def _parse_date(value: Optional[str], field_name: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field_name} 格式应为 YYYY-MM-DD")


@router.get("/users", summary="可查询费用的用户列表（管理员）")
def users(current_user: dict = Depends(get_current_user)):
    _require_admin(current_user)
    rows = db.query_all(
        """SELECT pers_id, username, pers_name, comp_name
           FROM shm_user
           WHERE status=1
           ORDER BY comp_name, username"""
    )
    return {"items": rows or []}


@router.get("/summary", summary="API 费用汇总（管理员）")
def summary(
    comp_name: Optional[str] = Query(None, description="按公司筛选"),
    pers_id: Optional[str] = Query(None, description="按用户筛选"),
    start_date: Optional[str] = Query(None, description="开始日期 YYYY-MM-DD"),
    end_date: Optional[str] = Query(None, description="结束日期 YYYY-MM-DD（含当天）"),
    group_by: str = Query("user", pattern="^(user|type)$", description="user 按用户 / type 按类型"),
    current_user: dict = Depends(get_current_user),
):
    _require_admin(current_user)
    start_at = _parse_date(start_date, "start_date")
    end_day = _parse_date(end_date, "end_date")
    end_at = end_day + timedelta(days=1) if end_day else None
    return usage_summary(
        comp_name=comp_name,
        pers_id=pers_id,
        start_at=start_at,
        end_at=end_at,
        group_by=group_by,
    )


@router.get("/records", summary="API 费用明细（管理员）")
def records(
    comp_name: Optional[str] = Query(None, description="按公司筛选"),
    pers_id: Optional[str] = Query(None, description="按用户筛选"),
    usage_type: Optional[str] = Query(None, description="deepseek_ocr / asr_realtime"),
    start_date: Optional[str] = Query(None, description="开始日期 YYYY-MM-DD"),
    end_date: Optional[str] = Query(None, description="结束日期 YYYY-MM-DD（含当天）"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    with_raw: bool = Query(False, description="是否返回上游原始 usage（JSON）"),
    current_user: dict = Depends(get_current_user),
):
    _require_admin(current_user)

    where = []
    params = []
    if comp_name:
        where.append("a.comp_name=%s")
        params.append(comp_name)
    if pers_id:
        where.append("a.pers_id=%s")
        params.append(pers_id)
    if usage_type:
        where.append("a.usage_type=%s")
        params.append(usage_type)
    if start_date:
        where.append("a.created_at >= %s")
        params.append(_parse_date(start_date, "start_date"))
    if end_date:
        end_day = _parse_date(end_date, "end_date")
        where.append("a.created_at < %s")
        params.append(end_day + timedelta(days=1))
    where_sql = " AND ".join(where) if where else "1=1"

    total_row = db.query_one(
        f"SELECT COUNT(*) AS cnt FROM shm_api_usage a WHERE {where_sql}",
        tuple(params),
    )
    offset = (page - 1) * page_size
    raw_column = ", a.raw_usage" if with_raw else ""
    rows = db.query_all(
        f"""SELECT a.id, a.comp_name, a.pers_id, a.usage_type, a.biz_type, a.biz_id,
                   a.model, a.request_id, a.input_tokens, a.output_tokens, a.total_tokens,
                   a.cache_hit_tokens, a.audio_seconds, a.unit_price, a.amount, a.currency,
                   a.status, a.error_msg, a.created_at{raw_column},
                   COALESCE(u.username, '') AS username,
                   COALESCE(u.pers_name, '') AS pers_name
            FROM shm_api_usage a
            LEFT JOIN shm_user u ON u.pers_id = a.pers_id
            WHERE {where_sql}
            ORDER BY a.id DESC
            LIMIT %s OFFSET %s""",
        tuple(params) + (page_size, offset),
    )

    items = []
    for row in rows or []:
        item = dict(row)
        item["unit_price"] = f"{Decimal(str(item.get('unit_price') or 0)):.8f}"
        item["amount"] = f"{Decimal(str(item.get('amount') or 0)):.8f}"
        if isinstance(item.get("created_at"), datetime):
            item["created_at"] = item["created_at"].strftime("%Y-%m-%d %H:%M:%S")
        if with_raw:
            raw_value = item.get("raw_usage")
            if isinstance(raw_value, str):
                try:
                    item["raw_usage"] = json.loads(raw_value)
                except Exception:
                    item["raw_usage"] = {"raw": raw_value}
            elif raw_value is None:
                item["raw_usage"] = {}
        items.append(item)

    return {
        "total": int(total_row["cnt"] if total_row else 0),
        "page": page,
        "page_size": page_size,
        "items": items,
    }
