"""历次评估对比路由（/rehab/clinical/comparison/*，R17，只读）。

沿用 compact 契约与 GYL_FEATURE_REHAB 开关；纯查询，不写审计。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from ....core.db import DatabaseError, db
from ....core.logging import get_logger
from ...legacy import SCHEMA_COMPACT, fail, ok, payload
from .comparison import ComparisonStore

logger = get_logger("gylapi.rehab.comparison")
router = APIRouter(prefix="/rehab/clinical/comparison", tags=["rehab-comparison"])


def _ok(data: Any) -> Any:
    return ok(data, schema=SCHEMA_COMPACT, format_datetime=False)


def _handle(exc: Exception) -> Any:
    if isinstance(exc, (ValueError, TypeError)):
        logger.warning("rehab_comparison_param_invalid reason=%s: %s", type(exc).__name__, exc)
        return fail("参数格式错误", schema=SCHEMA_COMPACT)
    if isinstance(exc, DatabaseError):
        logger.error("rehab_comparison_db_failed reason=%s: %s", type(exc).__name__, exc, exc_info=True)
        return fail("历次评估对比查询失败", schema=SCHEMA_COMPACT)
    # 未预期异常：带消息 + 完整堆栈，否则日志只有一个类名无法定位。
    logger.error("rehab_comparison_request_failed reason=%s: %s", type(exc).__name__, exc, exc_info=True)
    return fail("历次评估对比服务异常", schema=SCHEMA_COMPACT)


@router.get("/overview")
def overview(request: Request) -> Any:
    """按住院号取患者历次住院列表与各次评定概况。"""
    try:
        data = payload(request)
        pid = str(data.get("patient_id") or "").strip()
        if not pid:
            return fail("patient_id 不能为空", schema=SCHEMA_COMPACT)
        return _ok(ComparisonStore(db).overview(pid))
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.get("/timeline")
def timeline(request: Request) -> Any:
    """指定患者+评定单的跨住院历次记录（含期别、数值与方向）。"""
    try:
        data = payload(request)
        pid = str(data.get("patient_id") or "").strip()
        sheet = str(data.get("sheet_code") or "").strip()
        if not pid or not sheet:
            return fail("patient_id / sheet_code 不能为空", schema=SCHEMA_COMPACT)
        return _ok(ComparisonStore(db).timeline(pid, sheet))
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.get("/detail")
def detail(request: Request) -> Any:
    """单条评定记录全字段，供并列原文查看。"""
    try:
        data = payload(request)
        if not data.get("record_id"):
            return fail("record_id 不能为空", schema=SCHEMA_COMPACT)
        item = ComparisonStore(db).detail(int(data["record_id"]))
        if not item:
            return fail("评定记录不存在", schema=SCHEMA_COMPACT)
        return _ok(item)
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)
