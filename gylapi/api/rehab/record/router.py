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

# 列表接口统一硬上限：前端可指定 1..MAX_LIST_LIMIT，超过按上限截断，
# 防止传 limit=999999 拖垮查询/响应。
MAX_LIST_LIMIT = 1000


def _limit(data: dict[str, Any], default: int, maximum: int = MAX_LIST_LIMIT) -> int:
    try:
        value = int(data.get("limit") or default)
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, maximum))

# ---- 住院 / 医嘱 / 计划（Phase 1）----
@router.get("/visits")
def list_visits(request: Request) -> Any:
    try:
        data = _params(request)
        rows = ClinicalStore(db).list_visits(
            patient_id=data.get("patient_id") or None,
            visit_no=data.get("visit_no") or None,
            keyword=data.get("keyword") or None,
            limit=_limit(data, 200),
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
            limit=_limit(data, 500),
        )
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/orders/sync")
def sync(request: Request) -> Any:
    """手动同步 HIS 医嘱：与定时任务走同一抓取链路（只读 HIS PG，不接受前端传行）。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("医嘱同步需 confirm=true")
        if data.get("rows"):
            raise ClinicalError("医嘱同步只能从 HIS 抓取，不接受手动 rows")
        from .sync_job import sync_from_his

        stats = sync_from_his(operator=_operator(data))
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
            limit=_limit(data, 500),
        )
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.get("/plans/unassigned")
def list_unassigned_plans(request: Request) -> Any:
    """待分配计划：active 且尚未被任何分配引用的治疗计划（主数据页手动分配用）。"""
    try:
        data = _params(request)
        rows = ClinicalStore(db).list_unassigned_plans(limit=_limit(data, 500))
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/plan/assign")
def assign_plan(request: Request) -> Any:
    """把待分配（active）计划手动分配给治疗师/评估师。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("分配计划需 confirm=true")
        if not data.get("plan_id") or not data.get("staff_id"):
            raise ClinicalError("plan_id / staff_id 不能为空")
        with_assess = str(data.get("with_assessment", "")).strip().lower() in ("1", "true", "yes", "on")
        result = svc.assign_plan(
            ClinicalStore(db),
            plan_id=int(data["plan_id"]),
            staff_id=int(data["staff_id"]),
            role=str(data.get("role") or ""),
            assign_date=str(data.get("assign_date") or ""),
            slot=str(data.get("slot") or "AM"),
            operator=_operator(data),
            with_assessment=with_assess,
        )
        return _ok(result)
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/plan/next-treat")
def set_plan_next_treat(request: Request) -> Any:
    """设置/修改治疗计划的下次治疗时间（与患者约定的时间，每次治疗后可改）。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("设置下次治疗时间需 confirm=true")
        if not data.get("plan_id"):
            raise ClinicalError("plan_id 不能为空")
        row = ClinicalStore(db).set_plan_next_treat(
            int(data["plan_id"]), data.get("next_treat_at"), operator=_operator(data),
        )
        return _ok(row)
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


# 治疗执行明细接口（/treatment/logs、/execution/add、/execution/import）已下线：
# 运行期治疗事实只来自治疗记录单（rehab_form_record, kind=log），不再保存执行明细表。

# ---- 评定单（Phase 2）----
@router.get("/assessments")
def list_assessments(request: Request) -> Any:
    try:
        data = _params(request)
        rows = ClinicalStore(db).list_assessments(
            visit_no=data.get("visit_no") or None,
            patient_id=data.get("patient_id") or None,
            need_review=int(data["need_review"]) if data.get("need_review") not in (None, "") else None,
            limit=_limit(data, 500),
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


def _signer(data: dict[str, Any]) -> tuple[str, str]:
    """取当前登录人签名身份（来自 OA sessionStorage 注入的 user_id / user_name）。"""
    user_id = str(data.get("user_id") or "").strip()
    user_name = str(data.get("user_name") or "").strip()
    if not user_id or not user_name:
        raise ClinicalError("缺少签名人身份（user_id / user_name）")
    return user_id, user_name


@router.post("/sign/doctor")
def sign_doctor(request: Request) -> Any:
    """医生电子签名：云签推送 + 时间戳 + 落痕 +（可选）回填文书签名字段。

    相比旧版（仅落 sign_log、缺 type/bizSn/时间戳、签名发不出去），此处走完整链路。
    签名人取 OA 登录态注入的 user_id / user_name。
    """
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("医生签名需 confirm=true")
        if not data.get("biz_id"):
            raise ClinicalError("biz_id 不能为空")
        user_id, user_name = _signer(data)

        from .doctor_sign import doctor_sign as _doctor_sign

        _bf = data.get("backfill", True)
        backfill = _bf if isinstance(_bf, bool) else str(_bf).strip().lower() in _TRUE
        result = _doctor_sign(
            user_id=user_id, user_name=user_name,
            biz_type=str(data.get("biz_type") or "assessment"),
            biz_id=str(data["biz_id"]),
            msg=str(data.get("msg") or ""),
            operator=user_name,
            patient_name=str(data.get("patient_name") or ""),
            visit_no=str(data.get("visit_no") or ""),
            dept_name=str(data.get("dept_name") or ""),
            record_id=str(data.get("record_id") or ""),
            sign_field=str(data.get("sign_field") or ""),
            backfill=backfill,
        )
        return _ok(result)
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/sign/revoke")
def revoke_sign(request: Request) -> Any:
    """撤销本人医生签名：sign_log 只打标保留原文，文书签名字段清空并退回 submitted。

    归属以云签账号 user_id 校验，非本人签名直接拒绝；重复撤销同样拒绝。
    """
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("撤销签名需 confirm=true")
        if not data.get("biz_id"):
            raise ClinicalError("biz_id 不能为空")
        user_id, user_name = _signer(data)

        from .doctor_sign import revoke_doctor_sign as _revoke

        result = _revoke(
            user_id=user_id, user_name=user_name,
            biz_type=str(data.get("biz_type") or "assessment"),
            biz_id=str(data["biz_id"]), operator=user_name,
            record_id=str(data.get("record_id") or ""),
            sign_field=str(data.get("sign_field") or ""),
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
            limit=_limit(data, 200),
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
    """历史患者分页列表：合并文书会话与就诊表去重，支持姓名/编号模糊搜索、入院日期区间过滤与治疗状态筛选（active/stopped/none）。"""
    try:
        data = _params(request)
        page = int(data["page"]) if data.get("page") else 1
        page_size = int(data["page_size"]) if data.get("page_size") else 20
        keyword = str(data.get("keyword") or "").strip()
        admit_from = str(data.get("admit_from") or "").strip()
        admit_to = str(data.get("admit_to") or "").strip()
        item_code = str(data.get("item_code") or "").strip()
        order_status = str(data.get("order_status") or "").strip()
        # 项目过滤/治疗状态过滤依赖作废登记表，确保首次使用时已自举建表。
        if item_code or order_status:
            ClinicalStore(db).ensure_void_schema()
        return _ok(FormStore(db).list_patients(
            page=page, page_size=page_size, keyword=keyword,
            admit_from=admit_from, admit_to=admit_to, item_code=item_code,
            order_status=order_status,
        ))
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@forms_router.get("/patient-history")
def patient_history(request: Request) -> Any:
    """历史患者一站式查询：就诊史 / 医嘱 / 治疗计划 / 治疗记录单 / 历史文书单据。

    patient_id 必填。records 带 kind（assessment 评定单 / log 记录单）；
    治疗事实只来自治疗记录单（records 中 kind=log 的已提交/已签名单据），
    不再返回已停用的执行明细表。全部参数化查询，无数据返回空列表。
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
        records = fs.list_patient_documents(pid)
        # 治疗记录单（已提交/已签名，kind=log）：运行期治疗事实唯一来源
        summary_by_plan = cs.treatment_log_summary_by_plan(patient_id=pid)
        for p in plans:
            s = summary_by_plan.get(str(p.get("his_order_id") or ""))
            p["doc_count"] = int(s["doc_count"]) if s else 0
            p["session_count"] = int(s["session_count"]) if s else 0
            p["doc_start_date"] = s["start_date"] if s else ""
            p["doc_end_date"] = s["end_date"] if s else ""
            p["doc_records"] = s["records"] if s else []
        treatment_sheets = cs._attached_log_sheets(patient_id=pid)
        return _ok({
            "patient_id": pid,
            "patient": cs.get_patient_summary(pid),
            "visits": visits,
            "orders": orders,
            "plans": plans,
            "treatment_sheets": treatment_sheets,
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
        if data.get("expected_revision") in (None, ""):
            raise FormError("expected_revision 不能为空")
        return _ok(FormStore(db).update_record(
            int(data["record_id"]), values, _operator_form(data),
            expected_revision=int(data["expected_revision"]),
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


