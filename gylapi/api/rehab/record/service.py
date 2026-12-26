"""康复临床业务编排层（Phase 1-3）。

职责：医嘱同步字段映射与入库、计划生成、评定单生成（含选单/护栏/分期）、分配评分。
医生签名由 record/doctor_sign.py 独立编排；纯规则判定在 rules.py，持久化在 store.py。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Iterable, Mapping, Sequence

from ....core.logging import get_logger
from .. import clinical_config as cfg
from . import rules
from .store import ClinicalError, ClinicalStore

logger = get_logger("gylapi.rehab.clinical")

# ============================================================================
# 医嘱字段映射配置层（R1）
# ----------------------------------------------------------------------------
# HIS 医嘱主表实际列名/取值未最终联调，映射集中在此处，联调只改这里不改逻辑。
# 默认键名来自真实导出 康复类医嘱.xlsx 的中文列名；sync_job 传入的原始行 dict
# 既可能是中文键（历史导入 CSV/xlsx），也可能是 HIS PG 的英文别名（联调时配置）。
# ============================================================================
ORDER_FIELD_MAP = {
    "patient_id": ("住院号", "patient_id", "zhuyuanhao"),
    "visit_no": ("病人住院id", "病人住院ID", "visit_no", "bingrenzyid"),
    "visit_seq": ("住院次数", "visit_seq", "zhuyuancs"),
    "patient_name": ("病人姓名", "patient_name", "xingming", "bingrenxm"),
    "gender": ("性别", "gender", "xingbie", "xingbiemc"),
    "age": ("年龄", "age", "nianling"),
    "admit_date": ("入院时间", "admit_date", "ruyuan", "ruyuansj", "入院日期"),
    "discharge_date": ("出院时间", "discharge_date", "chuyuan", "chuyuansj", "出院日期"),
    "bed_no": ("床号", "bed_no", "chuanghao", "dangqiancwbm"),
    "ward_name": ("病区", "ward_name", "bingqu", "dangqianbqmc"),
    "item_code": ("医嘱项目id", "医嘱项目ID", "item_code", "yizhuxmid"),
    "item_name": ("医嘱名称", "item_name", "yizhumc"),
    "frequency_text": ("频次", "frequency_text", "pincl", "pincimc"),
    "order_flag": ("医嘱标志", "order_flag", "yizhubz", "changqilsbz"),  # 长嘱/临嘱
    "start_at": ("医嘱开始执行时间", "start_at", "kaishisj"),
    "end_at": ("医嘱结束时间", "end_at", "jieshusj"),
    "status": ("医嘱状态", "status", "yizhuzt"),
    "dept_code": ("病人科室id", "dept_code", "bingrenksid", "dangqianksid"),
    "dept_name": ("病人科室", "dept_name", "bingrenksmc", "dangqianksmc"),
    "diagnosis": ("入院诊断", "diagnosis", "ruyuanzd", "diagnosis_admit"),
    "diagnosis_discharge": ("出院诊断", "diagnosis_discharge", "chuyuanzd", "diagnosis_discharge"),
}

# HIS 医嘱ID（医嘱记录唯一项）：他处 his_order_id 一律取它，缺失时才回退项目ID。
HIS_ORDER_ID_FIELDS = ("医嘱ID", "yizhuid", "his_order_id")

# 长嘱/临嘱取值归一化
_LONG_VALUES = frozenset({"长嘱", "长期", "long", "1"})
_TEMP_VALUES = frozenset({"临嘱", "临时", "temp", "0"})


def _field(raw: Mapping[str, Any], name: str, default: Any = "") -> Any:
    """按 FIELD_MAP 的候选键名依次取值，命中即返回；避免散落的字段名判断。"""
    for key in ORDER_FIELD_MAP.get(name, (name,)):
        if key in raw and raw[key] not in (None, ""):
            return raw[key]
    return default


def _as_date(raw: Mapping[str, Any], name: str) -> date | datetime | None:
    """只把能解析成日期的值写进 rehab_visit 的 DATE 列，脏值直接忽略。"""
    value = _parse_dt(_field(raw, name, None))
    return value if isinstance(value, (date, datetime)) else None


def normalize_order(raw: Mapping[str, Any]) -> dict[str, Any]:
    """把一条 HIS 原始行（中文键或英文别名）归一化为 rehab_order 入库结构。

    纯函数，无 DB。返回结构含 visit/order 两段落库所需字段。
    """
    flag = str(_field(raw, "order_flag", "")).strip()
    if flag in _LONG_VALUES:
        order_type = cfg.ORDER_LONG
    elif flag in _TEMP_VALUES:
        order_type = cfg.ORDER_TEMP
    else:
        # 无法识别时：频次「一次」视为临嘱，否则长嘱（保守）
        freq_text = str(_field(raw, "frequency_text", "")).strip()
        order_type = cfg.ORDER_TEMP if freq_text == "一次" else cfg.ORDER_LONG

    freq_text = str(_field(raw, "frequency_text", "")).strip()
    freq_per_day, _ = rules.parse_frequency(freq_text)

    status_raw = str(_field(raw, "status", "")).strip()
    # 结束时间：长嘱在院执行中（已执行/在用）为空，停止/撤销时回填
    end_at = _field(raw, "end_at", None) or None
    if status_raw in ("已执行", "在用", "执行中", "active"):
        end_at = None

    item_name = str(_field(raw, "item_name", "")).strip()
    diagnosis = str(_field(raw, "diagnosis", "")).strip()
    diagnosis_discharge = str(_field(raw, "diagnosis_discharge", "")).strip()
    # 诊断映射优先入院诊断，缺失时退回院的
    diag_for_map = diagnosis or diagnosis_discharge

    return {
        # 医嘱ID 是医嘱记录的唯一项；缺省才回退项目ID（兼容旧测试数据）
        "his_order_id": str(
            _field(raw, "his_order_id", "")
            or next((str(raw.get(k)).strip() for k in HIS_ORDER_ID_FIELDS if raw.get(k)), "")
            or _field(raw, "item_code", "")
        ),
        "his_version": str(_field(raw, "his_version", "1") or "1"),
        "patient_id": str(_field(raw, "patient_id", "")),
        "visit_no": str(_field(raw, "visit_no", "")),
        "visit_seq": rules.parse_visit_seq(_field(raw, "visit_seq", 0)),
        "patient_name": str(_field(raw, "patient_name", "")),
        "gender": str(_field(raw, "gender", "")).strip(),
        "age": str(_field(raw, "age", "")).strip(),
        "admit_date": _as_date(raw, "admit_date"),
        "discharge_date": _as_date(raw, "discharge_date"),
        "bed_no": str(_field(raw, "bed_no", "")).strip(),
        "ward_name": str(_field(raw, "ward_name", "")).strip(),
        "order_type": order_type,
        "item_code": str(_field(raw, "item_code", "")),
        "item_name": item_name,
        "start_at": _parse_dt(_field(raw, "start_at", None)),
        "end_at": _parse_dt(end_at),
        "frequency_text": freq_text,
        "frequency_per_day": freq_per_day,
        "status": _normalize_status(status_raw, order_type),
        "dept_code": str(_field(raw, "dept_code", "")),
        "dept_name": str(_field(raw, "dept_name", "")),
        "diagnosis": diag_for_map,
        "diagnosis_admit": diagnosis,
        "diagnosis_discharge": diagnosis_discharge,
        "raw_json": dict(raw),
        "special_type": rules.detect_special(item_name),
    }


def _parse_dt(value: Any) -> Any:
    """把常见 HIS 时间字符串转 datetime；失败原样返回交给 DB 判空。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return value


def _normalize_status(raw: str, order_type: str) -> str:
    """HIS 医嘱状态 → 康复系统状态。

    - 已停止 → stopped：治疗周期正常结束（计划结束、不再滚动，保留历史）；
    - 已撤销 → cancelled：周期中途停止（计划结束、不再进行，关闭未完成待办）；
    - 已执行/已确认 → active；其余未确认状态不会进入 SQL。
    """
    if raw in ("已撤销", "撤销", "取消", "cancelled", "canceled", "作废"):
        return "cancelled"
    if raw in ("已停止", "停止", "stopped"):
        return "stopped"
    if raw in ("已执行", "active", "在用", "执行中", "已确认"):
        return "active"
    if raw in ("completed", "完成"):
        return "completed"
    return "synced"


def sync_orders(
    store: ClinicalStore,
    rows: Iterable[Mapping[str, Any]],
    *,
    operator: str,
) -> dict[str, int]:
    """医嘱同步主流程（R1/R2/R6）：归一化→幂等入库→建就诊→建计划。

    医嘱状态语义（2026-12-24 确认）：
      - stopped（已停止）：治疗周期正常结束，计划置 stopped，不再滚动，保留历史；
      - cancelled（已撤销）：周期中途停止，计划置 cancelled，不再进行并关闭该计划未完成待办；
      - 其余：计划置 active。

    游标推进在调用方整批成功后执行（此处返回统计，sync_job 负责 set_sync_state）。
    """
    stats = {"rows": 0, "orders_new": 0, "orders_updated": 0, "visits": 0,
             "plans_new": 0, "plans_updated": 0, "tasks_closed": 0}
    # 先按 visit_no 收集，取每住院最早开始的计划标 is_first
    earliest_by_visit: dict[str, Any] = {}
    normalized: list[dict[str, Any]] = []
    for raw in rows:
        item = normalize_order(raw)
        if not item["visit_no"] or not item["his_order_id"]:
            logger.warning(
                "医嘱同步跳过缺少关键字段（rehab.record.service.sync_orders）"
                "病人住院id=%s 医嘱名称=%s",
                item["visit_no"], item["item_name"],
            )
            continue
        normalized.append(item)
        start = item["start_at"]
        cur_early = earliest_by_visit.get(item["visit_no"])
        if start and (cur_early is None or (str(start) < str(cur_early))):
            earliest_by_visit[item["visit_no"]] = start

    for item in normalized:
        stats["rows"] += 1
        # 建/更新就诊（patient_id=住院号）
        store.upsert_visit(
            patient_id=item["patient_id"],
            visit_no=item["visit_no"],
            visit_seq=item["visit_seq"],
            patient_name=item["patient_name"],
            gender=item["gender"],
            age=item["age"],
            bed_no=item["bed_no"],
            ward_name=item["ward_name"],
            dept_code=item["dept_code"],
            dept_name=item["dept_name"],
            diagnosis_admit=item["diagnosis_admit"],
            diagnosis_discharge=item["diagnosis_discharge"],
            admit_date=item["admit_date"],
            discharge_date=item["discharge_date"],
        )
        stats["visits"] += 1
        # 幂等建医嘱
        _, is_new = store.upsert_order(item)
        stats["orders_new" if is_new else "orders_updated"] += 1
        # 建计划（一条医嘱一个）
        is_first = (
            item["start_at"] is not None
            and str(earliest_by_visit.get(item["visit_no"])) == str(item["start_at"])
        )
        plan_item = dict(item)
        plan_item["is_first"] = 1 if is_first else 0
        # 医嘱状态 → 计划状态：已停止/已撤销都结束周期，但含义不同
        if item["status"] in ("stopped", "cancelled"):
            plan_item["status"] = item["status"]
        else:
            plan_item["status"] = "active"
        plan_id, plan_new = store.upsert_plan(plan_item, operator=operator)
        if plan_new:
            stats["plans_new"] += 1
        else:
            stats["plans_updated"] += 1
        # 已撤销：关闭该计划下未完成待办，不再进行
        if item["status"] == "cancelled" and plan_id:
            closed = store.close_open_tasks_for_plan(plan_id, operator=operator)
            stats["tasks_closed"] += int(closed or 0)
    return stats


# ============================================================================
# 评定单生成（Phase 2，R3/R4/R5/R6/R7/R11）
# ============================================================================
def build_assessment_plan(
    store: ClinicalStore,
    plan_id: int,
    *,
    operator: str,
    is_new: bool,
    done_days: int = 0,
    assignee: str = "",
) -> list[int]:
    """为单个治疗计划生成评定单（通用 + 特殊命中），返回 assessment_id 列表。

    通用评定取 is_first 计划算 D；特殊评定按该计划自身的 D。
    assignee 为待办（待选模板/待复核）的负责人：默认当前操作人；分配评估师时传
    被分配评估师姓名，让待办落到真正要做评定的人身上。
    """
    plan = store.get_plan(plan_id)
    if not plan:
        raise ClinicalError("治疗计划不存在")
    result: list[int] = []

    # ---- 通用评定（一次住院一份，用 is_first 计划的 D）----
    if plan.get("is_first"):
        d = done_days or int(plan.get("done_days") or 0)
        phase_count = rules.phase_count_from_days(d)
        mappings = store.list_mappings()
        mapping_result = rules.match_general_template(
            plan.get("diagnosis") or "", plan.get("dept_name") or "",
            mappings, is_new=is_new,
        )
        general = {
            "patient_id": plan.get("patient_id"),
            "visit_no": plan.get("visit_no"),
            "plan_id": plan_id,
            "kind": "general",
            "template_code": mapping_result["sheet_code"],
            "template_candidates": "",
            "phase_count": phase_count,
            "pick_mode": "manual" if mapping_result["need_pick"] else "auto",
            "guardrail_group": mapping_result["clinical_group"],
            "reason": mapping_result["reason"],
            "need_review": mapping_result["need_review"],
            "status": "pending",
        }
        aid = store.create_assessment(general, operator=operator)
        result.append(aid)
        # 映射不到（新数据）→ 生成 template_pick 待办
        if mapping_result["need_pick"]:
            store.add_task({
                "type": "template_pick", "source_type": "assessment", "source_id": str(aid),
                "patient_id": plan.get("patient_id"), "visit_no": plan.get("visit_no"),
                "assignee": assignee or operator, "remark": "通用评定单科室+诊断映射不到，请人工选择模板",
            }, operator=operator)
        # 老数据强制映射 → need_review 待办
        if mapping_result["need_review"]:
            store.add_task({
                "type": "need_review", "source_type": "assessment", "source_id": str(aid),
                "patient_id": plan.get("patient_id"), "visit_no": plan.get("visit_no"),
                "assignee": "", "remark": "老数据强制映射模板，请复核",
            }, operator=operator)

    # ---- 特殊评定（命中一项就加一份，按该计划自身 D）----
    special_type = str(plan.get("special_type") or "")
    if special_type:
        d = done_days or int(plan.get("done_days") or 0)
        phase_count = rules.phase_count_from_days(d)
        candidates = list(cfg.SPECIAL_CANDIDATES.get(special_type, ()))
        # 尝试用医嘱名称细分词预选
        preselect = rules.pick_subkeyword(plan.get("item_name") or "", special_type)
        if preselect:
            template_code = preselect
            pick_mode = "auto"
            reason = "subkeyword"
        elif is_new:
            template_code = ""
            pick_mode = "manual"
            reason = "unresolved"
        else:
            template_code = rules.deterministic_pick(
                [plan.get("visit_no"), plan.get("his_order_id"), special_type], candidates
            )
            pick_mode = "history_random"
            reason = "history_random"
        special = {
            "patient_id": plan.get("patient_id"),
            "visit_no": plan.get("visit_no"),
            "plan_id": plan_id,
            "kind": "special",
            "special_type": special_type,
            "template_code": template_code,
            "template_candidates": ",".join(candidates),
            "phase_count": phase_count,
            "pick_mode": pick_mode,
            "guardrail_group": "",
            "reason": reason,
            "need_review": 0,
            "status": "pending",
        }
        aid = store.create_assessment(special, operator=operator)
        result.append(aid)
        if not template_code:
            store.add_task({
                "type": "template_pick", "source_type": "assessment", "source_id": str(aid),
                "patient_id": plan.get("patient_id"), "visit_no": plan.get("visit_no"),
                "assignee": assignee or operator, "remark": f"特殊项目（{special_type}）多选一，请人工选择模板",
            }, operator=operator)
    return result


# ============================================================================
# 分配评分算法（Phase 3，R9，确定性评分）
# ============================================================================
def validate_swap(assignments: Sequence[Mapping[str, Any]]) -> None:
    """调换硬校验（R10/#9）：所有待调换任务必须「未开始」且同日。"""
    if not assignments:
        raise ClinicalError("没有可调换的任务")
    dates = {str(a.get("assign_date")) for a in assignments}
    if len(dates) != 1:
        raise ClinicalError("只能调换同一天的任务")
    for a in assignments:
        if str(a.get("start_status")) != "未开始":
            raise ClinicalError("已开始或已执行的任务不可调换")


# ============================================================================
# 管理员手动分配（待分配计划 → 治疗师 / 评估师）
# ============================================================================
def assign_plan(
    store: ClinicalStore,
    *,
    plan_id: int,
    staff_id: int,
    role: str,
    assign_date: str,
    slot: str,
    operator: str,
    with_assessment: bool = False,
) -> dict[str, Any]:
    """管理员把待分配计划手动分配给治疗师/评估师。

    - 计划必须存在且为 active，否则不允许分配；
    - role 只能是 therapist / assessor，且必须与所选人员岗位一致；
    - 写 rehab_assignment（source=manual），保留 plan_id/visit_no/patient_id；
    - with_assessment=True 且角色为 assessor 时，为计划生成评定单（通用+特殊）。
    """
    from .. import config as rehab_cfg
    from ..schedule.store import RehabStore

    plan = store.get_plan(int(plan_id))
    if not plan:
        raise ClinicalError("治疗计划不存在")
    if str(plan.get("status") or "") != "active":
        raise ClinicalError("只有 active 计划可分配（已停止/已撤销不再分配）")
    role_code = str(role or "").strip()
    if role_code not in (rehab_cfg.ROLE_THERAPIST, rehab_cfg.ROLE_ASSESSOR):
        raise ClinicalError("分配岗位必须是 therapist（治疗师）或 assessor（评估师）")
    staff = RehabStore(store._db).get_staff(int(staff_id))
    if not staff:
        raise ClinicalError("分配人员不存在")
    if str(staff.get("role") or "") != role_code:
        raise ClinicalError("分配岗位与人员岗位不一致")
    if not str(assign_date or "").strip():
        raise ClinicalError("分配日期不能为空")
    slot_code = str(slot or "AM").strip().upper()
    if slot_code not in ("AM", "PM"):
        raise ClinicalError("时段只能是 AM 或 PM")

    aid = store.upsert_assignment({
        "assign_date": str(assign_date).strip(),
        "slot": slot_code,
        "patient_id": str(plan.get("patient_id") or ""),
        "visit_no": str(plan.get("visit_no") or ""),
        "plan_id": int(plan_id),
        "staff_id": int(staff_id),
        "role": role_code,
        "source": "manual",
        "start_status": "未开始",
    }, operator=operator)

    staff_name = str(staff.get("staff_name") or "")
    assessment_ids: list[int] = []
    if with_assessment and role_code == rehab_cfg.ROLE_ASSESSOR:
        assessment_ids = build_assessment_plan(
            store, int(plan_id), operator=operator, is_new=True, done_days=0,
            assignee=staff_name,
        )

    # 分配后自动生成待办提醒被分配人员：治疗师=待治疗（可跳转补记录），评估师=待评定。
    # 待办按 (type, source_type=assignment, source_id=assign_id, assignee) 幂等。
    task_type = "treat_today" if role_code == rehab_cfg.ROLE_THERAPIST else "assessment_initial"
    remark = (
        f"已分配：{plan.get('item_name','')}（{assign_date} {slot_code}）"
        + ("，请完成首次治疗并补记录" if role_code == rehab_cfg.ROLE_THERAPIST else "，请完成首次评定")
    )
    task_id = store.add_task({
        "type": task_type,
        "source_type": "assignment",
        "source_id": str(aid),
        "patient_id": str(plan.get("patient_id") or ""),
        "visit_no": str(plan.get("visit_no") or ""),
        "assignee": staff_name,
        "due_at": str(assign_date).strip() + (" 08:00:00" if slot_code == "AM" else " 13:00:00"),
        "remark": remark,
    }, operator=operator)

    logger.info(
        "手动分配计划完成（rehab.record.service.assign_plan）计划=%s 岗位=%s 人员=%s 分配=%s 待办=%s 评定单=%s",
        plan_id, role_code, staff_id, aid, task_id, assessment_ids,
    )
    return {"assign_id": aid, "plan_id": int(plan_id), "role": role_code,
            "assessment_ids": assessment_ids, "task_id": task_id}
