"""康复主数据页接口：文书模板/导入 + 评定映射 + 治疗项目主数据。URL 不变。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request

from ....core.db import db
from ..common import (_TRUE, _confirmed, _docx_dir, _form_operator, _handle,
                      _handle_exception, _ok, _operator, _params,
                      _require_admin, _valid_common_rows)
from ..record.store import ClinicalError, ClinicalStore
from .converter import docx_has_visuals, docx_to_draft, docx_to_log, list_docx
from .store import FormError, FormStore
from .treatment_item_store import TreatmentItemError, TreatmentItemStore

router = APIRouter(prefix="/rehab/forms", tags=["rehab-forms"])
forms_router = router  # 兼容按页面语义引用；注册表仍只挂一次
clinical_router = APIRouter(prefix="/rehab/clinical", tags=["rehab-clinical"])

@forms_router.get("/bootstrap")
def bootstrap(request: Request) -> Any:
    try:
        data = _params(request)
        store = FormStore(db)
        return _ok({
            "groups": store.list_groups(),
            "templates": store.list_templates(
                include_deleted=str(data.get("include_deleted", "")).lower() in _TRUE,
                template_type=str(data.get("template_type") or "")[:16] or None,
            ),
        })
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@forms_router.get("/template")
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


@forms_router.post("/template/save")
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
            template_type=str(data.get("template_type") or "")[:16],
        )
        return _ok(item)
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@forms_router.post("/template/update")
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
            template_type=str(data.get("template_type") or "")[:16],
        ))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@forms_router.post("/template/copy")
def copy_template(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("复制模板需 confirm=true")
        store = FormStore(db)
        operator = _require_admin(store, data)
        if not data.get("template_id"):
            raise FormError("template_id 不能为空")
        return _ok(store.copy_template(int(data["template_id"]), operator))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@forms_router.post("/template/publish")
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


@forms_router.post("/template/delete")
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


@forms_router.post("/template/restore")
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


@forms_router.get("/import/list")
def import_list(request: Request) -> Any:
    try:
        data = _params(request)
        store = FormStore(db)
        _require_admin(store, data)
        return _ok({"files": list_docx(_docx_dir())})
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@forms_router.post("/import")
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
        # 让前端识别「表头 + 空白记录行」的简单表：生成记录单模板后载入设计器校对
        draft["log"] = docx_to_log(path) is not None
        return _ok(draft)
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@forms_router.post("/log/import")
def import_log(request: Request) -> Any:
    """把「表头 + 空白记录行」的简单 docx 生成记录单模板，由前端载入设计器供校对。"""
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


@forms_router.post("/log/structure")
def save_log_structure(request: Request) -> Any:
    """保存用户自定义的记录单结构（表头字段/记录列），新建发布版本，历史单子不受影响。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("修改记录单结构需 confirm=true")
        store = FormStore(db)
        operator = _require_admin(store, data)
        template_id = data.get("template_id")
        schema = data.get("schema")
        if not template_id or not isinstance(schema, dict):
            raise FormError("template_id 和 schema 必填")
        item = store.save_log_structure(int(template_id), schema, operator)
        return _ok(item)
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)



# ---- 评定映射 / 治疗项目（原临床路由）----
@clinical_router.get("/assessment/mapping")
def list_mapping(request: Request) -> Any:
    try:
        _params(request)
        return _ok({"rows": ClinicalStore(db).list_mappings()})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@clinical_router.post("/assessment/mapping/save")
def save_mapping(request: Request) -> Any:
    """新增/编辑通用评定单映射，需 confirm=true。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("保存映射需 confirm=true")
        return _ok(ClinicalStore(db).save_mapping(
            int(data.get("mapping_id") or 0), data, operator=_operator(data)
        ))
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@clinical_router.post("/assessment/mapping/toggle")
def toggle_mapping(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("启停映射需 confirm=true")
        if not data.get("mapping_id"):
            raise ClinicalError("mapping_id 不能为空")
        return _ok(ClinicalStore(db).toggle_mapping(
            int(data["mapping_id"]), enabled=data.get("enabled", 1), operator=_operator(data)
        ))
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@clinical_router.post("/config/seed")
def seed_config(request: Request) -> Any:
    """幂等写入映射与特殊项目种子（运维一次性执行）。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("写配置种子需 confirm=true")
        return _ok(ClinicalStore(db).seed_config(operator=_operator(data)))
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)

# ---- 治疗项目主数据（管理端「主数据维护」）----
@clinical_router.get("/treatment-items")
def list_treatment_items(request: Request) -> Any:
    try:
        data = _params(request)
        result = TreatmentItemStore(db).list_items(
            keyword=data.get("keyword") or "",
            enabled=int(data["enabled"]) if data.get("enabled") not in (None, "") else None,
            page=int(data.get("page") or 1),
            page_size=int(data.get("page_size") or 20),
        )
        return _ok(result)
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@clinical_router.post("/treatment-item/save")
def save_treatment_item(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise TreatmentItemError("保存治疗项目需 confirm=true")
        return _ok(TreatmentItemStore(db).upsert_item(data, operator=_operator(data)))
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@clinical_router.post("/treatment-item/toggle")
def toggle_treatment_item(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise TreatmentItemError("启停治疗项目需 confirm=true")
        if not data.get("item_id"):
            raise TreatmentItemError("item_id 不能为空")
        return _ok(TreatmentItemStore(db).set_enabled(
            int(data["item_id"]), enabled=data.get("enabled", 1), operator=_operator(data)
        ))
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@clinical_router.post("/treatment-item/delete")
def delete_treatment_item(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise TreatmentItemError("删除治疗项目需 confirm=true")
        if not data.get("item_id"):
            raise TreatmentItemError("item_id 不能为空")
        return _ok(TreatmentItemStore(db).delete_item(int(data["item_id"]), operator=_operator(data)))
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@clinical_router.post("/treatment-items/import")
def import_treatment_items(request: Request) -> Any:
    """批量导入治疗项目（来自对照表），按 item_code 幂等，需 confirm=true。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise TreatmentItemError("导入治疗项目需 confirm=true")
        rows = data.get("rows") or []
        if not isinstance(rows, list) or not rows:
            raise TreatmentItemError("rows 必须是非空数组")
        return _ok(TreatmentItemStore(db).import_items(rows, operator=_operator(data)))
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)

