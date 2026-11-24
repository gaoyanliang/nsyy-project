"""历史记录：语音 / 报告分页查询，按客户姓名、身份证号、关键词筛选，公司隔离。"""
import json
import logging
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Query, HTTPException
from fastapi.responses import FileResponse

from ..database import db
from ..security import mask_id_card
from ..storage import get_storage
from .deps import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/history", tags=["历史记录"])


def _paginate(table: str, comp: str, customer_name: str, id_card: str,
              page: int, page_size: int, biz_type: str) -> dict:
    where = ["r.comp_name = %s", "r.deleted_at IS NULL"]
    params = [comp]
    if customer_name:
        where.append("r.customer_name LIKE %s")
        params.append(f"%{customer_name}%")
    if id_card:
        where.append("r.id_card = %s")
        params.append(id_card)
    wsql = " AND ".join(where)

    total = db.query_one(
        f"SELECT COUNT(*) AS cnt FROM {table} r WHERE {wsql}", tuple(params)
    )["cnt"]
    offset = (page - 1) * page_size
    rows = db.query_all(
        f"""SELECT r.*,
                   u.id AS cost_usage_id,
                   u.amount AS cost_amount,
                   u.currency AS cost_currency,
                   u.usage_type AS cost_usage_type
            FROM {table} r
            LEFT JOIN (
                SELECT biz_id, MAX(id) AS usage_id
                FROM shm_api_usage
                WHERE biz_type=%s
                GROUP BY biz_id
            ) latest ON latest.biz_id = r.id
            LEFT JOIN shm_api_usage u ON u.id = latest.usage_id
            WHERE {wsql}
            ORDER BY r.created_at DESC
            LIMIT %s OFFSET %s""",
        (biz_type,) + tuple(params) + (page_size, offset),
    )
    items = []
    for r in rows:
        d = dict(r)
        if d.get("id_card"):
            d["id_card_masked"] = mask_id_card(d["id_card"])
        if "abnormal_items" in d:
            try:
                d["abnormal_items"] = json.loads(d.get("abnormal_items") or "[]")
            except Exception:
                d["abnormal_items"] = []
        # 未结算（会话还没结束）时不返回 0，避免前端显示成“费用 0 元”
        if d.get("cost_usage_id") is None or d.get("cost_amount") is None:
            d["cost_amount"] = None
        else:
            d["cost_amount"] = f"{Decimal(str(d['cost_amount'])):.8f}"
        d["cost_currency"] = d.get("cost_currency") or "CNY"
        items.append(d)
    return {"total": total, "page": page, "page_size": page_size, "items": items}


@router.get("/voice", summary="语音历史")
def voice_history(
    customer_name: Optional[str] = Query(None),
    id_card: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    current_user: dict = Depends(get_current_user),
):
    return _paginate(
        "shm_voice_record", current_user["comp_name"],
        customer_name or "", id_card or "", page, page_size, "voice",
    )


@router.get("/report", summary="报告 OCR 文字历史")
def report_history(
    customer_name: Optional[str] = Query(None),
    id_card: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    current_user: dict = Depends(get_current_user),
):
    return _paginate(
        "shm_report_record", current_user["comp_name"],
        customer_name or "", id_card or "", page, page_size, "report",
    )


@router.delete("/voice/{record_id}", summary="软删除语音记录")
def delete_voice(record_id: int, current_user: dict = Depends(get_current_user)):
    affected = db.execute(
        "UPDATE shm_voice_record SET deleted_at=NOW() WHERE id=%s AND comp_name=%s AND deleted_at IS NULL",
        (record_id, current_user["comp_name"]),
    )[1]
    if not affected:
        raise HTTPException(status_code=404, detail="记录不存在或已删除")
    return {"message": "语音记录已删除"}


@router.delete("/report/{record_id}", summary="软删除报告记录")
def delete_report(record_id: int, current_user: dict = Depends(get_current_user)):
    # file_md5 加后缀释放唯一键，使同一份报告删除后可重新上传
    affected = db.execute(
        """UPDATE shm_report_record
           SET deleted_at=NOW(), file_md5=CONCAT(file_md5, '_del_', id)
           WHERE id=%s AND comp_name=%s AND deleted_at IS NULL""",
        (record_id, current_user["comp_name"]),
    )[1]
    if not affected:
        raise HTTPException(status_code=404, detail="记录不存在或已删除")
    return {"message": "报告记录已删除"}


@router.get("/audio/{record_id}", summary="播放/下载录音文件")
def audio_file(record_id: int, current_user: dict = Depends(get_current_user)):
    row = db.query_one(
        "SELECT audio_key FROM shm_voice_record WHERE id=%s AND comp_name=%s AND deleted_at IS NULL",
        (record_id, current_user["comp_name"]),
    )
    if not row or not row.get("audio_key"):
        # 兼容录音文件未上传成功的历史数据：返回空响应
        from fastapi.responses import Response
        return Response(status_code=204)
    path = get_storage().get_path(row["audio_key"])
    ext = row["audio_key"].rsplit(".", 1)[-1].lower()
    mime_map = {"webm": "audio/webm", "wav": "audio/wav", "mp3": "audio/mpeg",
                "ogg": "audio/ogg", "m4a": "audio/mp4", "aac": "audio/aac"}
    return FileResponse(path, media_type=mime_map.get(ext, "audio/webm"))
