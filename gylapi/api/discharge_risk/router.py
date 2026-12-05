"""discharge_risk 域路由（8 端点，FastAPI 版）。

旧路径前缀 ``/dr`` 保持不变；响应严格按旧 ``dr_api_response`` 契约：
成功 ``{"code":20000,"data":...}``（无 res）、失败 ``{"code":50000,"res":...}``（无 data，HTTP 200）。
端点用同步 def，FastAPI 在线程池执行，避免阻塞事件循环。
"""

from __future__ import annotations

import json as jsonlib
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, File, Request, UploadFile

from ...core.logging import get_logger
from .response import DrBizError, dr_ok
from . import redis_store
from .crud import query_patient_detail, query_patients, rescore_one
from .database import get_session
from .service import (
    MAX_FILE_SIZE,
    build_patient_update,
    daily_statistics,
    do_import,
    parse_date,
    parse_date_end,
    parse_import_content,
    patient_row,
)

logger = get_logger("gylapi.discharge_risk")
router = APIRouter(tags=["discharge_risk"])


def _require(json_data: dict, *keys: str) -> None:
    for key in keys:
        if not json_data.get(key):
            raise DrBizError(f"{key} 和 date_end 必填" if key == "date_start" else f"{key} 必填")


@router.post("/dr/patients/import")
def import_patients(request: Request, db: Any = Depends(get_session)):
    # BodyCaptureMiddleware 已把 JSON body 解析到 request.state.json_body：
    # 数组会被包成 {"_list": [...]}，与旧 dr_api_response 的收集方式一致。
    body = request.state.json_body
    items = body if isinstance(body, list) else (body or {}).get("_list") or []
    if not items:
        raise DrBizError("请求体必须是患者数组，例如 [{...}]")

    token = redis_store.new_token()
    if not redis_store.acquire_lock("lock:import", expire=900, token=token):
        raise DrBizError("已有导入任务执行中，请稍后重试")
    try:
        result = do_import(db, items, start_row=1)
        redis_store.clear_stat_cache()
        return dr_ok(result)
    finally:
        redis_store.release_lock("lock:import", token=token)


@router.post("/dr/patients/import-file")
def import_file(file: UploadFile = File(...), db: Any = Depends(get_session)):
    token = redis_store.new_token()
    if not redis_store.acquire_lock("lock:import", expire=900, token=token):
        raise DrBizError("已有导入任务执行中，请稍后重试")
    try:
        content = file.file.read()
        if not content:
            raise DrBizError("文件为空")
        if len(content) > MAX_FILE_SIZE:
            raise DrBizError("文件超过 50MB，请分批导入")
        try:
            raw_items = parse_import_content(content, file.filename or "")
        except ValueError as exc:
            raise DrBizError(str(exc)) from exc
        if not raw_items:
            raise DrBizError("未解析到任何患者数据")
        result = do_import(db, raw_items, start_row=2)
        redis_store.clear_stat_cache()
        return dr_ok(result)
    finally:
        redis_store.release_lock("lock:import", token=token)


@router.post("/dr/patients/score")
def rescore(request: Request, db: Any = Depends(get_session)):
    data = request.state.json_body or {}
    date_start = data.get("date_start")
    date_end = data.get("date_end")
    _require(data, "date_start")
    if not date_end:
        raise DrBizError("date_end 必填")
    try:
        start = datetime.strptime(date_start, "%Y-%m-%d")
        end = parse_date_end(date_end)
    except ValueError as exc:
        raise DrBizError("日期格式应为 YYYY-MM-DD") from exc

    from .crud import rescore_by_range

    result = rescore_by_range(db, start, end)
    redis_store.clear_stat_cache()
    return dr_ok(result)


@router.get("/dr/patients")
def list_patients(
    page: str | None = None,
    page_size: str | None = None,
    date_start: str | None = None,
    date_end: str | None = None,
    risk_level: str | None = None,
    dept: str | None = None,
    discharge_type: str | None = None,
    keyword: str | None = None,
    db: Any = Depends(get_session),
):
    try:
        page_i = int(page or 1)
        size_i = int(page_size or 20)
    except ValueError as exc:
        raise DrBizError("page / page_size 必须是整数") from exc
    if page_i < 1 or size_i < 1 or size_i > 100:
        raise DrBizError("page>=1 且 1<=page_size<=100")

    params = {
        "date_start": parse_date(date_start),
        "date_end": parse_date(date_end),
        "risk_level": risk_level,
        "dept": dept,
        "discharge_type": discharge_type,
        "keyword": keyword,
        "page": page_i,
        "page_size": size_i,
    }
    total, rows = query_patients(db, params)
    return dr_ok({
        "total": total, "page": page_i, "page_size": size_i,
        "items": [patient_row(r) for r in rows],
    })


@router.post("/dr/patients/{patient_id}/rescore")
def rescore_single(patient_id: int, db: Any = Depends(get_session)):
    result = rescore_one(db, patient_id)
    if not result:
        raise DrBizError("patient not found")
    redis_store.clear_stat_cache()
    return dr_ok(result)


@router.put("/dr/patients/{patient_id}")
def update_patient(patient_id: int, request: Request, db: Any = Depends(get_session)):
    payload = {k: v for k, v in (request.state.json_body or {}).items() if k != "patient_id"}
    from pydantic import ValidationError

    try:
        fields, parsed = build_patient_update(payload)
    except ValidationError as exc:
        raise DrBizError(str(exc)) from exc
    if not fields:
        raise DrBizError("没有需要更新的字段")

    from .crud import update_patient_fields

    result = update_patient_fields(db, patient_id, fields)
    if not result:
        raise DrBizError("patient not found")
    redis_store.clear_stat_cache()
    return dr_ok(result)


@router.get("/dr/patients/{patient_id}")
def patient_detail(patient_id: int, db: Any = Depends(get_session)):
    data = query_patient_detail(db, patient_id)
    if not data:
        raise DrBizError("patient not found")
    return dr_ok(data)


@router.get("/dr/statistics/daily")
def statistics_daily(
    date_start: str | None = None,
    date_end: str | None = None,
    dept: str | None = None,
    discharge_type: str | None = None,
    keyword: str | None = None,
    db: Any = Depends(get_session),
):
    if not date_start or not date_end:
        raise DrBizError("date_start 和 date_end 必填")

    cache_key = f"stat:daily:{date_start}:{date_end}:{dept or ''}:{discharge_type or ''}:{keyword or ''}"
    cached = redis_store.cache_get(cache_key)
    if cached:
        return dr_ok(jsonlib.loads(cached))
    try:
        result = daily_statistics(db, date_start, date_end, dept, discharge_type, keyword)
    except ValueError as exc:
        raise DrBizError("日期格式应为 YYYY-MM-DD") from exc
    redis_store.cache_set(cache_key, jsonlib.dumps(result, ensure_ascii=False), ex=60)
    return dr_ok(result)
