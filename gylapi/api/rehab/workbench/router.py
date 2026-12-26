"""康复工单页接口：个人工作台、待办、分配与调换。URL 不变。"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Request

from ....core.db import db
from ..common import _TRUE, _confirmed, _handle, _ok, _operator, _params
from ..record import service as svc
from ..record.store import ClinicalError, ClinicalStore

router = APIRouter(prefix="/rehab/clinical", tags=["rehab-clinical"])

# ---- 康复工单工作台（个人统计 + 当日/近3天待治疗）----
@router.get("/workbench")
def workbench(request: Request) -> Any:
    """个人工作台：待办/调班/年假调休统计 + 指定区间待治疗列表（含文书状态）。

    staff_id 必填；date 可选（默认服务端当天，YYYY-MM-DD，也是统计基准）；
    days 可选（默认 4=当天+近3天，决定区间起点）；
    end_date 可选（默认=date，覆盖view未来日期，用于“后一天”翻页）。
    """
    try:
        data = _params(request)
        raw_sid = str(data.get("staff_id") or "").strip()
        his_hint = str(data.get("his_account") or "").strip()
        name_hint = str(data.get("staff_name") or "").strip()
        if raw_sid:
            if not raw_sid.isdigit():
                raise ClinicalError("staff_id 必须是数字")
            sid = int(raw_sid)
        elif his_hint or name_hint:
            # 手机端免先拉全量人员名单：HIS 账号优先、姓名兜底定位 staff_id
            sid = 0
            if his_hint:
                hit = db.query_one(
                    "SELECT staff_id FROM rehab_staff WHERE his_account=%s LIMIT 1",
                    (his_hint,),
                )
                if hit:
                    sid = int(hit["staff_id"])
            if not sid and name_hint:
                hit = db.query_one(
                    "SELECT staff_id FROM rehab_staff WHERE staff_name=%s LIMIT 1",
                    (name_hint,),
                )
                if hit:
                    sid = int(hit["staff_id"])
        else:
            raise ClinicalError("staff_id 或 staff_name 不能为空")
        today_raw = str(data.get("date") or "").strip()
        if today_raw:
            try:
                base = date.fromisoformat(today_raw)
            except ValueError as exc:
                raise ClinicalError("date 必须是 YYYY-MM-DD") from exc
        else:
            base = date.today()
        # 日期范围：支持 start_date/end_date 显式区间（默认全部未完成待办时用宽区间）；
        # 兼容旧的 date/days/end_date 口径。
        explicit_start = str(data.get("start_date") or "").strip()
        end_raw = str(data.get("end_date") or "").strip()
        explicit_days = data.get("days") not in (None, "")
        # 显式 start_date，或只给 end_date 不给 days → 新区间口径；否则兼容旧 days/end_date 口径
        if explicit_start or (end_raw and not explicit_days):
            try:
                start = (date.fromisoformat(explicit_start) if explicit_start
                         else base - timedelta(days=59))
                end = date.fromisoformat(end_raw) if end_raw else base + timedelta(days=30)
            except ValueError as exc:
                raise ClinicalError("start_date / end_date 必须是 YYYY-MM-DD") from exc
            if end < start:
                raise ClinicalError("end_date 不能早于 start_date")
            if (end - start).days > 400:
                start = end - timedelta(days=400)
            days = (end - start).days + 1
        else:
            days = int(data.get("days") or 4)
            days = max(1, min(days, 15))
            start = base - timedelta(days=days - 1)
            if end_raw:
                try:
                    end = date.fromisoformat(end_raw)
                except ValueError as exc:
                    raise ClinicalError("end_date 必须是 YYYY-MM-DD") from exc
                if end < start:
                    raise ClinicalError("end_date 不能早于区间起点")
                end = min(end, start + timedelta(days=60))  # 防止超宽区间拖垮查询
            else:
                end = base
        if not sid:
            # 登录人未匹配到康复人员名单：不阻断页面，交给 /tasks 的姓名降级拉取
            return _ok({
                "stats": {
                    "staff_id": 0, "staff_name": name_hint,
                    "todo": 0, "swap_pending": 0,
                    "annual_leave_days": 0, "comp_leave_days": 0,
                },
                "date": base.isoformat(), "days": days, "rows": [],
            })
        store = ClinicalStore(db)
        stats = store.workbench_stats(staff_id=sid, today=base.isoformat())
        rows = store.workbench_treatment(
            staff_id=sid, start_date=start.isoformat(), end_date=end.isoformat()
        )
        return _ok({"stats": stats, "date": base.isoformat(), "days": days, "rows": rows})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


# ---- 待办（Phase 3）----
@router.get("/tasks")
def list_tasks(request: Request) -> Any:
    try:
        data = _params(request)
        rows = ClinicalStore(db).list_tasks(
            assignee=data.get("assignee") or None,
            patient_id=data.get("patient_id") or None,
            status=data.get("status") or None,
            ttype=data.get("type") or None,
            date_from=data.get("date_from") or None,
            date_to=data.get("date_to") or None,
            limit=max(1, min(int(data.get("limit") or 300), 1000)),
        )
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/task/close")
def close_task(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("完成待办需 confirm=true")
        if not data.get("task_id"):
            raise ClinicalError("task_id 不能为空")
        return _ok(ClinicalStore(db).close_task(int(data["task_id"]), operator=_operator(data)))
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


# ---- 分配与调换（Phase 3）----
@router.get("/assignments")
def list_assignments(request: Request) -> Any:
    try:
        data = _params(request)
        rows = ClinicalStore(db).list_assignments(
            assign_date=data.get("assign_date") or None,
            date_from=data.get("date_from") or None,
            date_to=data.get("date_to") or None,
            staff_id=int(data["staff_id"]) if data.get("staff_id") else None,
            patient_id=data.get("patient_id") or None,
        )
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/assignment/upsert")
def upsert_assignment(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("分配需 confirm=true")
        if not data.get("assign_date") or not data.get("staff_id") or not data.get("patient_id"):
            raise ClinicalError("assign_date / staff_id / patient_id 不能为空")
        aid = ClinicalStore(db).upsert_assignment(data, operator=_operator(data))
        return _ok({"assign_id": aid})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.get("/swaps")
def list_swaps(request: Request) -> Any:
    try:
        data = _params(request)
        rows = ClinicalStore(db).list_swaps(
            assign_date=data.get("assign_date") or None,
            status=data.get("status") or None,
            to_staff=int(data["to_staff"]) if data.get("to_staff") else None,
        )
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/swap/request")
def request_swap(request: Request) -> Any:
    """发起调换：仅未开始任务（R10）。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("发起调换需 confirm=true")
        raw_ids = [x for x in (data.get("assign_ids") or []) if x]
        assign_ids: list[int] = []
        for x in raw_ids:
            try:
                assign_ids.append(int(x))
            except (TypeError, ValueError):
                raise ClinicalError("assign_ids 必须都是数字")
        if not data.get("assign_date") or not assign_ids or not data.get("to_staff"):
            raise ClinicalError("assign_date / assign_ids / to_staff 不能为空")
        store = ClinicalStore(db)
        assigns = db.query_all(
            f"SELECT assign_date, start_status, staff_id FROM rehab_assignment "
            f"WHERE assign_id IN ({','.join(['%s']*len(assign_ids))})",
            tuple(assign_ids),
        )
        svc.validate_swap(assigns)
        # from_staff 取任务当前所属人（发起调换的医生），不接受任意入参伪造
        from_staff = int(assigns[0]["staff_id"]) if assigns else 0
        sid = store.create_swap({
            "assign_date": data["assign_date"],
            "from_staff": from_staff,
            "to_staff": int(data["to_staff"]),
            "assign_ids": ",".join(str(x) for x in assign_ids),
        }, operator=_operator(data))
        store.add_task({
            "type": "swap_request", "source_type": "swap", "source_id": str(sid),
            "assignee": str(data.get("to_staff") or ""), "remark": "待确认任务调换",
        }, operator=_operator(data))
        return _ok({"swap_id": sid})
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)


@router.post("/swap/decide")
def decide_swap(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise ClinicalError("处理调换需 confirm=true")
        if not data.get("swap_id") or data.get("agree") is None:
            raise ClinicalError("swap_id / agree 不能为空")
        agree = str(data["agree"]).lower() in _TRUE
        return _ok(ClinicalStore(db).decide_swap(int(data["swap_id"]), agree, operator=_operator(data)))
    except Exception as exc:  # noqa: BLE001
        return _handle(exc)

