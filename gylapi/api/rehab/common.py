"""康复域共用的请求/错误约束（页面路由只保留业务端点）。"""
from __future__ import annotations

import os
import zipfile
from pathlib import Path
from typing import Any

from fastapi import Request

from ...common.global_tools import SignError
from ...core.context import get_request_id
from ...core.db import DatabaseError
from ...core.logging import get_logger
from ..legacy import SCHEMA_COMPACT, fail, ok, payload
from . import config as cfg
from .master import schema as sc
from .master.store import FormError
from .master.treatment_item_store import TreatmentItemError
from .record.store import ClinicalError
from .record.sync_job import SyncAlreadyRunning
from .schedule.service import RehabError

logger = get_logger("gylapi.rehab.common")
_TRUE = frozenset({"1", "true", "yes", "on"})


def _params(request: Request) -> dict[str, Any]:
    return payload(request)


def _confirmed(data: dict[str, Any]) -> bool:
    return str(data.get("confirm", "")).strip().lower() in _TRUE


def _current_operator(data: dict[str, Any]) -> str:
    """当前登录人：前端 OA 会话注入的姓名，优先 operator_user_name，其次 operator。

    绝不回退到具体人名；取不到时统一记为「系统」（cfg.DEFAULT_OPERATOR），
    避免审计记录把操作冒记到某个人头上。
    """
    for key in ("operator_user_name", "operator", "name"):
        value = str(data.get(key) or "").strip()
        if value:
            return value
    return cfg.DEFAULT_OPERATOR


def _operator(data: dict[str, Any]) -> str:
    return _current_operator(data)


def _form_operator(data: dict[str, Any]) -> str:
    return _current_operator(data)


def _ok(data: Any) -> Any:
    return ok(data, schema=SCHEMA_COMPACT, format_datetime=False)


def _handle(exc: Exception) -> Any:
    """康复统一异常出口。

    规则：任何业务/数据库/未预期失败，都必须把真实异常原因写入日志与响应文案
    （中间件会把响应 res 记进 http_access_failed.business_msg），禁止只返回
    「康复临床服务异常」这类无法排障的固定文案。
    """
    if isinstance(exc, (ClinicalError, TreatmentItemError, RehabError, FormError,
                        sc.FormSchemaError, SyncAlreadyRunning, ValueError, TypeError)):
        logger.warning("rehab_clinical_business_failed reason=%s: %s", type(exc).__name__, exc)
        return fail(str(exc), schema=SCHEMA_COMPACT)
    if isinstance(exc, SignError):
        logger.warning("rehab_clinical_sign_failed reason=%s: %s", type(exc).__name__, exc)
        return fail(f"签名失败：{exc}", schema=SCHEMA_COMPACT)
    if isinstance(exc, (zipfile.BadZipFile, OSError)):
        reason = f"{type(exc).__name__}: {exc}"
        logger.warning("rehab_form_docx_invalid reason=%s", reason)
        return fail(f"docx 文件损坏或无法读取：{reason}", schema=SCHEMA_COMPACT)
    # 以下两类是系统级异常（SQL/表结构、未预期 bug）：完整原因与堆栈只进日志，
    # 响应只给可读文案 + request_id，避免把 SQL 片段/表名暴露给前端。
    rid = get_request_id() or "-"
    if isinstance(exc, DatabaseError):
        reason = f"{type(exc).__name__}: {exc}"
        logger.error("rehab_clinical_db_failed request_id=%s reason=%s", rid, reason, exc_info=True)
        return fail(f"康复临床数据库操作失败，请联系管理员（请求号 {rid}）", schema=SCHEMA_COMPACT)
    reason = f"{type(exc).__name__}: {exc}"
    logger.error("rehab_clinical_request_failed request_id=%s reason=%s", rid, reason, exc_info=True)
    return fail(f"康复临床服务异常，请联系管理员（请求号 {rid}）", schema=SCHEMA_COMPACT)


def _handle_exception(exc: Exception) -> Any:
    """兼容旧调用名；统一委托唯一异常出口，避免两套响应口径漂移。"""
    return _handle(exc)


def _valid_common_rows(value: Any) -> bool:
    """常用行/块校验：每项须含非空 id/name，且有旧版单行 row 或新版多行 rows。"""
    if not isinstance(value, list) or len(value) > 200:
        return False

    def _valid_row(row: Any) -> bool:
        return isinstance(row, dict) and isinstance(row.get("cells"), list)

    for item in value:
        if not isinstance(item, dict):
            return False
        if not str(item.get("id") or "").strip() or not str(item.get("name") or "").strip():
            return False
        rows = item.get("rows")
        if isinstance(rows, list) and 0 < len(rows) <= 200 and all(_valid_row(r) for r in rows):
            continue
        if _valid_row(item.get("row")):
            continue
        return False
    return True


def _require_admin(store: Any, data: dict[str, Any]) -> str:
    operator = _form_operator(data)
    if not store.is_admin(
        operator,
        his_account=str(data.get("his_account") or "").strip(),
        oa_username=str(data.get("oa_username") or "").strip(),
        emp_nub=str(data.get("emp_nub") or "").strip(),
    ):
        raise FormError(f"操作人「{operator}」不是康复管理员")
    return operator


def _docx_dir() -> Path:
    override = os.getenv("GYL_REHAB_FORMS_DOCX_DIR", "").strip()
    return Path(override) if override else Path(__file__).resolve().parent / "data" / "HIS康复评定单"
