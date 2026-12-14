"""康复电子文书路由：模板设计/发布与在线填单，沿用 rehab 的 compact 契约。"""

from __future__ import annotations

import os
import zipfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request

from ....core.db import DatabaseError, db
from ....core.logging import get_logger
from .. import config as cfg
from ...legacy import SCHEMA_COMPACT, fail, ok, payload
from ..service import RehabError
from . import schema as sc
from .converter import docx_has_visuals, docx_to_draft, docx_to_log, list_docx
from .store import FormError, FormStore

logger = get_logger("gylapi.rehab.forms")
router = APIRouter(prefix="/rehab/forms", tags=["rehab-forms"])

_TRUE = frozenset({"1", "true", "yes", "on"})


def _params(request: Request) -> dict[str, Any]:
    return payload(request)


def _confirmed(data: dict[str, Any]) -> bool:
    return str(data.get("confirm", "")).strip().lower() in _TRUE


def _operator(data: dict[str, Any]) -> str:
    return str(data.get("operator") or cfg.DEFAULT_OPERATOR).strip() or cfg.DEFAULT_OPERATOR


def _ok(data: Any) -> Any:
    return ok(data, schema=SCHEMA_COMPACT, format_datetime=False)


def _handle_exception(exc: Exception) -> Any:
    if isinstance(exc, (FormError, RehabError, sc.FormSchemaError)):
        logger.warning("rehab_form_business_failed reason=%s", str(exc))
        return fail(str(exc), schema=SCHEMA_COMPACT)
    if isinstance(exc, (TypeError, ValueError)):
        logger.warning("rehab_form_param_invalid reason=%s", type(exc).__name__)
        return fail("参数格式错误", schema=SCHEMA_COMPACT)
    if isinstance(exc, (zipfile.BadZipFile, OSError)):
        logger.warning("rehab_form_docx_invalid reason=%s", type(exc).__name__)
        return fail("docx 文件损坏或无法读取", schema=SCHEMA_COMPACT)
    if isinstance(exc, DatabaseError):
        logger.error("rehab_form_db_failed reason=%s", type(exc).__name__)
        return fail("康复文书数据库操作失败", schema=SCHEMA_COMPACT)
    logger.error("rehab_form_request_failed reason=%s", type(exc).__name__)
    return fail("康复文书服务异常", schema=SCHEMA_COMPACT)


def _require_admin(store: FormStore, data: dict[str, Any]) -> str:
    operator = _operator(data)
    if not store.is_admin(operator):
        raise FormError(f"操作人「{operator}」不是康复管理员")
    return operator


def _docx_dir() -> Path:
    override = os.getenv("GYL_REHAB_FORMS_DOCX_DIR", "").strip()
    return Path(override) if override else Path(__file__).resolve().parents[1] / "data" / "康复文书2026年12月"


@router.get("/bootstrap")
def bootstrap(request: Request) -> Any:
    try:
        _params(request)
        data = _params(request)
        store = FormStore(db)
        return _ok({
            "groups": store.list_groups(),
            "templates": store.list_templates(
                include_deleted=str(data.get("include_deleted", "")).lower() in _TRUE
            ),
        })
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.get("/template")
def get_template(request: Request) -> Any:
    try:
        data = _params(request)
        item = FormStore(db).get_template(
            template_id=int(data["template_id"]) if data.get("template_id") else None,
            sheet_code=str(data["sheet_code"]) if data.get("sheet_code") else None,
            version=int(data["version"]) if data.get("version") else None,
            published_only=str(data.get("published_only", "")).lower() in _TRUE,
            include_deleted=str(data.get("include_deleted", "")).lower() in _TRUE,
        )
        if not item:
            raise FormError("模板不存在")
        return _ok(item)
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/template/save")
def save_template(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("保存模板需 confirm=true")
        store = FormStore(db)
        operator = _require_admin(store, data)
        raw = data.get("template") or data.get("schema")
        if not isinstance(raw, dict):
            raise FormError("template 必须是对象")
        item = store.save_template(
            raw,
            operator,
            source_hash=str(data.get("source_hash") or "")[:64],
            remark=str(data.get("remark") or "")[:255],
        )
        return _ok(item)
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/template/update")
def update_template(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("修改模板需 confirm=true")
        store = FormStore(db)
        operator = _require_admin(store, data)
        if not data.get("template_id"):
            raise FormError("template_id 不能为空")
        return _ok(store.update_template(
            int(data["template_id"]),
            operator,
            name=str(data.get("name") or ""),
            remark=str(data.get("remark") or ""),
        ))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/template/publish")
def publish_template(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("发布模板需 confirm=true")
        store = FormStore(db)
        operator = _require_admin(store, data)
        if not data.get("template_id"):
            raise FormError("template_id 不能为空")
        return _ok(store.publish_template(int(data["template_id"]), operator))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/template/delete")
def delete_template(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("删除模板需 confirm=true")
        store = FormStore(db)
        operator = _require_admin(store, data)
        if not data.get("template_id"):
            raise FormError("template_id 不能为空")
        return _ok(store.delete_template(int(data["template_id"]), operator))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/template/restore")
def restore_template(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("恢复模板需 confirm=true")
        store = FormStore(db)
        operator = _require_admin(store, data)
        if not data.get("template_id"):
            raise FormError("template_id 不能为空")
        return _ok(store.restore_template(int(data["template_id"]), operator))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.get("/import/list")
def import_list(request: Request) -> Any:
    try:
        data = _params(request)
        store = FormStore(db)
        _require_admin(store, data)
        return _ok({"files": list_docx(_docx_dir())})
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/import")
def import_docx(request: Request) -> Any:
    try:
        data = _params(request)
        store = FormStore(db)
        _require_admin(store, data)
        name = str(data.get("file") or data.get("file_name") or "").strip()
        if not name or Path(name).name != name or not name.lower().endswith(".docx"):
            raise FormError("file 必须是 docx 文件名")
        base = _docx_dir().resolve()
        path = (base / name).resolve()
        if path.parent != base or not path.is_file():
            raise FormError("文件不存在或不在允许目录")
        draft = docx_to_draft(path)
        draft["has_visuals"] = docx_has_visuals(path)
        # 让前端一眼识别「表头 + 空白记录行」的简单表，直接生成记录单而不进设计器
        draft["log"] = docx_to_log(path) is not None
        return _ok(draft)
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/log/import")
def import_log(request: Request) -> Any:
    """把「表头 + 空白记录行」的简单 docx 直接生成记录单：不进设计器、不产生模板版本。"""
    try:
        data = _params(request)
        store = FormStore(db)
        operator = _require_admin(store, data)
        name = str(data.get("file") or data.get("file_name") or "").strip()
        if not name or Path(name).name != name or not name.lower().endswith(".docx"):
            raise FormError("file 必须是 docx 文件名")
        base = _docx_dir().resolve()
        path = (base / name).resolve()
        if path.parent != base or not path.is_file():
            raise FormError("文件不存在或不在允许目录")
        draft = docx_to_log(path)
        if not draft:
            raise FormError("该 docx 不是「一行表头 + 空白记录行」的简单记录表，请走普通导入")
        item = store.save_log_template(draft["sheets"][0], operator, draft["source_hash"])
        return _ok(item)
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.get("/session")
def get_session(request: Request) -> Any:
    try:
        data = _params(request)
        store = FormStore(db)
        if data.get("session_id"):
            item = store.get_session(int(data["session_id"]))
        else:
            sessions = store.find_sessions(
                str(data.get("patient_id") or "").strip(),
                str(data.get("visit_no") or "").strip(),
            )
            item = store.get_session(int(sessions[0]["session_id"])) if sessions else None
        if not item:
            raise FormError("填单会话不存在")
        return _ok(item)
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/session/create")
def create_session(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("新建会话需 confirm=true")
        operator = _operator(data)
        return _ok(FormStore(db).create_session(
            str(data.get("patient_id") or ""),
            str(data.get("visit_no") or ""),
            str(data.get("stage") or ""),
            operator,
        ))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.get("/history")
def list_history(request: Request) -> Any:
    try:
        data = _params(request)
        pid = str(data.get("patient_id") or "").strip()
        tid = int(data["template_id"]) if data.get("template_id") else None
        store = FormStore(db)
        # patient_id 为空时返回全局历史单子；有患者 ID 时按患者聚合（可按模板过滤）
        if not pid:
            limit = int(data["limit"]) if data.get("limit") else 100
            return _ok(store.list_history_all(limit))
        return _ok(store.list_history(pid, tid))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.get("/record")
def get_record(request: Request) -> Any:
    try:
        data = _params(request)
        item = FormStore(db).get_record(int(data["record_id"]))
        if not item:
            raise FormError("填单记录不存在")
        return _ok(item)
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/record/save")
def save_record(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("保存填单需 confirm=true")
        if not data.get("session_id") or not data.get("template_id"):
            raise FormError("session_id / template_id 不能为空")
        values = data.get("values")
        if not isinstance(values, dict):
            raise FormError("values 必须是对象")
        return _ok(FormStore(db).save_record(
            int(data["session_id"]), int(data["template_id"]), values, _operator(data),
        ))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/record/submit")
def submit_record(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("提交填单需 confirm=true")
        if not data.get("record_id"):
            raise FormError("record_id 不能为空")
        return _ok(FormStore(db).submit_record(int(data["record_id"]), _operator(data)))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.get("/preset/pref")
def get_preset_pref(request: Request) -> Any:
    """读取全科共享的评分预设覆盖/收藏；缺省返回空 dict/list。"""
    try:
        key = str(request.query_params.get("key", "")).strip()
        if key not in ("score_override", "favorite"):
            raise FormError("未知的预设类型")
        default: Any = {} if key == "score_override" else []
        return _ok(FormStore(db).get_preset_pref(key, default))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/preset/pref")
def save_preset_pref(request: Request) -> Any:
    """写入全科共享的评分预设覆盖/收藏，需 confirm=true。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("保存预设需 confirm=true")
        key = str(data.get("key", "")).strip()
        if key not in ("score_override", "favorite"):
            raise FormError("未知的预设类型")
        value = data.get("value")
        expected = dict if key == "score_override" else list
        if not isinstance(value, expected):
            raise FormError(f"预设数据格式错误，应为 {expected.__name__}")
        return _ok(FormStore(db).save_preset_pref(key, value, _operator(data)))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/record/sign")
def sign_record(request: Request) -> Any:
    """签名留痕：已提交记录标记为 signed（状态 + 签名人/时间 + 审计）。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("签名留痕需 confirm=true")
        if not data.get("record_id"):
            raise FormError("record_id 不能为空")
        return _ok(FormStore(db).sign_record(int(data["record_id"]), _operator(data)))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)
