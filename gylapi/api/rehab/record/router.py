"""康复记录页接口：就诊/医嘱/治疗/评定/签名/作废 + 历史患者与文书记录。URL 不变。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from ....core.db import db
from ..common import (_TRUE, _confirmed, _handle, _handle_exception, _ok,
                      _operator, _form_operator as _operator_form, _params,
                      _valid_common_rows)
from ..master.store import FormError, FormStore
from . import service as svc
from .store import ClinicalError, ClinicalStore

router = APIRouter(prefix="/rehab/clinical", tags=["rehab-clinical"])
forms_router = APIRouter(prefix="/rehab/forms", tags=["rehab-forms"])

# ---- 住院 / 医嘱 / 计划（Phase 1）----
@router.get("/visits")
def list_visits(request: Request) -> Any:
    try:
        data = _params(request)
        rows = ClinicalStore(db).list_visits(
            patient_id=data.get("patient_id") or None,
            visit_no=data.get("visit_no") or None,
            keyword=data.get("keyword") or None,
            limit=int(data.get("limit") or 200),
        )
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.get("/orders")
def list_orders(request: Request) -> Any:
    try:
        data = _params(request)
        rows = ClinicalStore(db).list_orders(
            visit_no=data.get("visit_no") or None,
            patient_id=data.get("patient_id") or None,
            order_type=data.get("order_type") or None,
            status=data.get("status") or None,
            limit=int(data.get("limit") or 500),
        )
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/orders/sync")
def sync(request: Request) -> Any:
    """手动/运维触发医嘱同步（rows 为归一化前的原始行数组）。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("医嘱同步需 confirm=true")
        rows = data.get("rows") or []
        if not isinstance(rows, list) or not rows:
            raise ClinicalError("rows 必须是非空数组")
        stats = svc.sync_orders(ClinicalStore(db), rows, operator=_operator(data))
        return _ok(stats)
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.get("/plans")
def list_plans(request: Request) -> Any:
    try:
        data = _params(request)
        rows = ClinicalStore(db).list_plans(
            visit_no=data.get("visit_no") or None,
            patient_id=data.get("patient_id") or None,
            status=data.get("status") or None,
            limit=int(data.get("limit") or 500),
        )
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/plan/finish")
def finish_plan(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("结束治疗需 confirm=true")
        if not data.get("plan_id"):
            raise ClinicalError("plan_id 不能为空")
        result = ClinicalStore(db).finish_plan(int(data["plan_id"]), operator=_operator(data))
        return _ok(result)
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.get("/treatment/logs")
def treatment_logs(request: Request) -> Any:
    try:
        data = _params(request)
        rows = ClinicalStore(db).list_treatment_logs(
            visit_no=data.get("visit_no") or None,
            plan_order_id=data.get("his_order_id") or None,
            limit=int(data.get("limit") or 500),
        )
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/execution/add")
def add_execution(request: Request) -> Any:
    """新增治疗记录（手动），同步累计 done_sessions/done_days。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("新增执行记录需 confirm=true")
        if not data.get("visit_no") or not data.get("treat_date"):
            raise ClinicalError("visit_no / treat_date 不能为空")
        result = ClinicalStore(db).add_treatment_log(
            data, operator=_operator(data), source="manual"
        )
        return _ok(result)
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/execution/import")
def import_execution(request: Request) -> Any:
    """导入历史收费流水（一条=一次治疗），幂等。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("导入执行记录需 confirm=true")
        rows = data.get("rows") or []
        if not isinstance(rows, list) or not rows:
            raise ClinicalError("rows 必须是非空数组")
        store = ClinicalStore(db)
        operator = _operator(data)
        imported = duplicated = 0
        for row in rows:
            # 历史流水: 病人住院id / 医嘱项目id / 发生日期 / 收费项目 / 计费人 / 计费日期
            item = {
                "visit_no": row.get("病人住院id") or row.get("visit_no") or "",
                "his_order_id": row.get("医嘱项目id") or row.get("his_order_id") or "",
                "patient_id": row.get("住院号") or row.get("patient_id") or "",
                "treat_date": row.get("发生日期") or row.get("treat_date"),
                "charge_item": row.get("收费项目名称") or row.get("charge_item") or "",
                "biller": row.get("计费人") or row.get("biller") or "",
                "charge_date": row.get("计费日期") or row.get("charge_date"),
            }
            if not item["visit_no"] or not item["treat_date"]:
                continue
            result = store.add_treatment_log(item, operator=operator, source="history_import")
            if result.get("duplicated"):
                duplicated += 1
            else:
                imported += 1
        return _ok({"imported": imported, "duplicated": duplicated})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


# ---- 评定单（Phase 2）----
@router.get("/assessments")
def list_assessments(request: Request) -> Any:
    try:
        data = _params(request)
        rows = ClinicalStore(db).list_assessments(
            visit_no=data.get("visit_no") or None,
            patient_id=data.get("patient_id") or None,
            need_review=int(data["need_review"]) if data.get("need_review") not in (None, "") else None,
            limit=int(data.get("limit") or 500),
        )
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/assessment/create")
def create_assessment(request: Request) -> Any:
    """为指定计划生成评定单（通用+特殊），is_new 决定新/老数据分流。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("生成评定单需 confirm=true")
        if not data.get("plan_id"):
            raise ClinicalError("plan_id 不能为空")
        ids = svc.build_assessment_plan(
            ClinicalStore(db), int(data["plan_id"]),
            operator=_operator(data),
            is_new=str(data.get("is_new", "true")).lower() in _TRUE,
            done_days=int(data.get("done_days") or 0),
        )
        return _ok({"assessment_ids": ids, "created": len(ids)})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)

@router.post("/assessment/pick-template")
def pick_template(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("选模板需 confirm=true")
        if not data.get("assessment_id") or not data.get("template_code"):
            raise ClinicalError("assessment_id / template_code 不能为空")
        result = ClinicalStore(db).pick_template(
            int(data["assessment_id"]), str(data["template_code"]), operator=_operator(data)
        )
        return _ok(result)
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)

# ---- 签名（Phase 2）----
@router.get("/signs")
def list_signs(request: Request) -> Any:
    try:
        data = _params(request)
        rows = ClinicalStore(db).list_signs(
            biz_type=data.get("biz_type") or None,
            biz_id=data.get("biz_id") or None,
        )
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/sign/doctor")
def sign_doctor(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("医生签名需 confirm=true")
        if not data.get("user_id") or not data.get("user_name") or not data.get("biz_id"):
            raise ClinicalError("user_id / user_name / biz_id 不能为空")
        result = svc.doctor_sign(
            ClinicalStore(db),
            user_id=str(data["user_id"]), user_name=str(data["user_name"]),
            biz_type=str(data.get("biz_type") or "assessment"),
            biz_id=str(data["biz_id"]), msg=str(data.get("msg") or data["biz_id"]),
            operator=_operator(data),
        )
        return _ok(result)
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/sign/patient")
def sign_patient(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("患者签名需 confirm=true")
        if not data.get("patient_name") or not data.get("biz_id"):
            raise ClinicalError("patient_name / biz_id 不能为空")
        result = svc.patient_sign(
            ClinicalStore(db),
            patient_name=str(data["patient_name"]),
            biz_type=str(data.get("biz_type") or "assessment"),
            biz_id=str(data["biz_id"]), operator=_operator(data),
        )
        return _ok(result)
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


# ---- 医嘱软作废（2026-12-21，按单条医嘱，支持恢复）----
@router.get("/voids")
def list_voids(request: Request) -> Any:
    """已作废医嘱列表（可按 patient_id 过滤），供前端展示与恢复。"""
    try:
        data = _params(request)
        _cs = ClinicalStore(db)
        _cs.ensure_void_schema()
        rows = _cs.list_voids(
            patient_id=data.get("patient_id") or None,
            limit=int(data.get("limit") or 200),
        )
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/order/void")
def void_order(request: Request) -> Any:
    """作废一条医嘱（软作废：只登记、不改历史数据，全局查询统一排除）。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("作废医嘱需 confirm=true")
        if not data.get("his_order_id"):
            raise ClinicalError("his_order_id 不能为空")
        _cs = ClinicalStore(db)
        _cs.ensure_void_schema()
        result = _cs.void_order(
            his_order_id=str(data["his_order_id"]),
            reason=str(data.get("reason") or ""),
            operator=_operator(data),
        )
        return _ok(result)
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/order/restore")
def restore_order(request: Request) -> Any:
    """恢复医嘱（撤销作废，历史数据从未改动）。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("恢复医嘱需 confirm=true")
        if not data.get("his_order_id"):
            raise ClinicalError("his_order_id 不能为空")
        _cs = ClinicalStore(db)
        _cs.ensure_void_schema()
        result = _cs.restore_order(
            his_order_id=str(data["his_order_id"]),
            operator=_operator(data),
        )
        return _ok(result)
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


# ---- 历史患者与文书记录（原 forms 路由）----
@forms_router.get("/session")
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


@forms_router.post("/session/create")
def create_session(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("新建会话需 confirm=true")
        operator = _operator_form(data)
        return _ok(FormStore(db).create_session(
            str(data.get("patient_id") or ""),
            str(data.get("visit_no") or ""),
            str(data.get("stage") or ""),
            operator,
        ))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@forms_router.get("/history")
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


@forms_router.get("/patients")
def list_patients(request: Request) -> Any:
    """历史患者分页列表：合并文书会话与就诊表去重，支持姓名/编号模糊搜索与入院日期区间过滤。"""
    try:
        data = _params(request)
        page = int(data["page"]) if data.get("page") else 1
        page_size = int(data["page_size"]) if data.get("page_size") else 20
        keyword = str(data.get("keyword") or "").strip()
        admit_from = str(data.get("admit_from") or "").strip()
        admit_to = str(data.get("admit_to") or "").strip()
        item_code = str(data.get("item_code") or "").strip()
        # 项目过滤依赖作废登记表，确保首次使用时已自举建表。
        if item_code:
            ClinicalStore(db).ensure_void_schema()
        return _ok(FormStore(db).list_patients(
            page=page, page_size=page_size, keyword=keyword,
            admit_from=admit_from, admit_to=admit_to, item_code=item_code,
        ))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@forms_router.get("/patient-history")
def patient_history(request: Request) -> Any:
    """历史患者一站式查询：就诊史 / 医嘱 / 治疗计划 / 治疗执行明细 / 历史文书单据。

    patient_id 必填。records 带 kind（assessment 评定单 / log 记录单），
    treatments 为 rehab_treatment_log 治疗执行明细。全部参数化查询，无数据返回空列表。
    """
    try:
        data = _params(request)
        pid = str(data.get("patient_id") or "").strip()
        if not pid:
            raise FormError("请输入患者 ID")
        cs = ClinicalStore(db)
        fs = FormStore(db)
        visits = cs.list_visits(patient_id=pid, limit=200)
        orders = cs.list_orders(patient_id=pid, limit=500)
        plans = cs.list_plans(patient_id=pid, limit=500)
        treatments = cs.list_treatment_logs(patient_id=pid, limit=500)
        records = fs.list_patient_documents(pid)
        return _ok({
            "patient_id": pid,
            "patient": cs.get_patient_summary(pid),
            "visits": visits,
            "orders": orders,
            "plans": plans,
            "treatments": treatments,
            "records": records,
        })
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@forms_router.get("/record")
def get_record(request: Request) -> Any:
    try:
        data = _params(request)
        item = FormStore(db).get_record(int(data["record_id"]))
        if not item:
            raise FormError("填单记录不存在")
        return _ok(item)
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@forms_router.post("/record/save")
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
            int(data["session_id"]), int(data["template_id"]), values, _operator_form(data),
            str(data.get("period") or ""),
        ))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@forms_router.post("/record/submit")
def submit_record(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("提交填单需 confirm=true")
        if not data.get("record_id"):
            raise FormError("record_id 不能为空")
        return _ok(FormStore(db).submit_record(int(data["record_id"]), _operator_form(data)))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@forms_router.post("/record/update")
def update_record(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("编辑历史记录需 confirm=true")
        if not data.get("record_id"):
            raise FormError("record_id 不能为空")
        values = data.get("values")
        if not isinstance(values, dict):
            raise FormError("values 必须是对象")
        return _ok(FormStore(db).update_record(
            int(data["record_id"]), values, _operator_form(data)
        ))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@forms_router.get("/preset/pref")
def get_preset_pref(request: Request) -> Any:
    """读取全科共享的评分预设覆盖/收藏；缺省返回空 dict/list。"""
    try:
        key = str(request.query_params.get("key", "")).strip()
        if key not in ("score_override", "favorite", "common_rows"):
            raise FormError("未知的预设类型")
        default: Any = {} if key == "score_override" else []
        return _ok(FormStore(db).get_preset_pref(key, default))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@forms_router.post("/preset/pref")
def save_preset_pref(request: Request) -> Any:
    """写入全科共享的评分预设覆盖/收藏，需 confirm=true。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("保存预设需 confirm=true")
        key = str(data.get("key", "")).strip()
        if key not in ("score_override", "favorite", "common_rows"):
            raise FormError("未知的预设类型")
        value = data.get("value")
        expected = dict if key == "score_override" else list
        if not isinstance(value, expected):
            raise FormError(f"预设数据格式错误，应为 {expected.__name__}")
        if key == "common_rows" and not _valid_common_rows(value):
            raise FormError("常用行数据格式错误")
        return _ok(FormStore(db).save_preset_pref(key, value, _operator_form(data)))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@forms_router.post("/record/sign")
def sign_record(request: Request) -> Any:
    """签名留痕：已提交记录标记为 signed（状态 + 签名人/时间 + 审计）。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise FormError("签名留痕需 confirm=true")
        if not data.get("record_id"):
            raise FormError("record_id 不能为空")
        return _ok(FormStore(db).sign_record(int(data["record_id"]), _operator_form(data)))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)
