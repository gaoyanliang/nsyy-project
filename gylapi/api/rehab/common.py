"""康复域共用的请求/错误约束（页面路由只保留业务端点）。"""
from __future__ import annotations

import os
import zipfile
from pathlib import Path
from typing import Any

from fastapi import Request

from ...common.global_tools import SignError
from ...core.db import DatabaseError
from ...core.logging import get_logger
from ..legacy import SCHEMA_COMPACT, fail, ok, payload
from . import config as cfg
from .master import schema as sc
from .master.store import FormError
from .master.treatment_item_store import TreatmentItemError
from .record.store import ClinicalError
from .schedule.service import RehabError

logger = get_logger("gylapi.rehab.common")
_TRUE = frozenset({"1", "true", "yes", "on"})


def _params(request: Request) -> dict[str, Any]:
    return payload(request)


def _confirmed(data: dict[str, Any]) -> bool:
    return str(data.get("confirm", "")).strip().lower() in _TRUE


def _operator(data: dict[str, Any]) -> str:
    return str(data.get("operator_user_name") or data.get("operator") or cfg.DEFAULT_OPERATOR).strip() or cfg.DEFAULT_OPERATOR


def _form_operator(data: dict[str, Any]) -> str:
    return str(data.get("operator") or cfg.DEFAULT_OPERATOR).strip() or cfg.DEFAULT_OPERATOR


def _ok(data: Any) -> Any:
    return ok(data, schema=SCHEMA_COMPACT, format_datetime=False)


def _handle(exc: Exception) -> Any:
    if isinstance(exc, (ClinicalError, TreatmentItemError, RehabError, ValueError, TypeError)):
        logger.warning("rehab_clinical_business_failed reason=%s", str(exc))
        return fail(str(exc), schema=SCHEMA_COMPACT)
    if isinstance(exc, SignError):
        logger.warning("rehab_clinical_sign_failed reason=%s", str(exc))
        return fail(f"签名失败：{exc}", schema=SCHEMA_COMPACT)
    if isinstance(exc, DatabaseError):
        # 数据库确定性错误也带堆栈与异常消息，便于定位是哪条 SQL/哪一行。
        logger.error("rehab_clinical_db_failed reason=%s: %s", type(exc).__name__, exc, exc_info=True)
        return fail("康复临床数据库操作失败", schema=SCHEMA_COMPACT)
    # 走到这里都是未预期的 bug（NameError/AttributeError/KeyError…）：
    # 必须打异常消息 + 完整堆栈，否则日志只有一个异常类名，无法定位源码行。
    logger.error("rehab_clinical_request_failed reason=%s: %s", type(exc).__name__, exc, exc_info=True)
    return fail("康复临床服务异常", schema=SCHEMA_COMPACT)


def _handle_exception(exc: Exception) -> Any:
    if isinstance(exc, (FormError, RehabError, ClinicalError, sc.FormSchemaError)):
        logger.warning("rehab_form_business_failed reason=%s", str(exc))
        return fail(str(exc), schema=SCHEMA_COMPACT)
    if isinstance(exc, (TypeError, ValueError)):
        # 参数错误带消息，能直接看到缺哪个字段/值不合法。
        logger.warning("rehab_form_param_invalid reason=%s: %s", type(exc).__name__, exc)
        return fail("参数格式错误", schema=SCHEMA_COMPACT)
    if isinstance(exc, (zipfile.BadZipFile, OSError)):
        logger.warning("rehab_form_docx_invalid reason=%s: %s", type(exc).__name__, exc)
        return fail("docx 文件损坏或无法读取", schema=SCHEMA_COMPACT)
    if isinstance(exc, DatabaseError):
        logger.error("rehab_form_db_failed reason=%s: %s", type(exc).__name__, exc, exc_info=True)
        return fail("康复文书数据库操作失败", schema=SCHEMA_COMPACT)
    # 未预期异常（如 NameError）：打消息 + 完整堆栈，日志格式化器会带
    # location（相对路径:行号 函数）和 exception 字段，一眼可见出错位置。
    logger.error("rehab_form_request_failed reason=%s: %s", type(exc).__name__, exc, exc_info=True)
    return fail("康复文书服务异常", schema=SCHEMA_COMPACT)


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
