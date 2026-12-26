"""康复排班域路由（新系统，采用 compact 旧契约）。

成功 ``{"code":20000,"data":...}``，失败 ``{"code":50000,"res":"..."}``，HTTP 均 200。
写接口必须显式 ``confirm=true``；未确认时只演练、不写库。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from ....core.db import DatabaseError, db
from ....core.logging import get_logger
from ...legacy import SCHEMA_COMPACT, fail, ok
from .. import config as cfg
from .backfill import run_backfill
from .service import RehabError, parse_date
from .store import RehabStore

logger = get_logger("gylapi.rehab")
router = APIRouter(prefix="/rehab", tags=["rehab"])

_TRUE = frozenset({"1", "true", "yes", "on"})


def _confirmed(data: dict[str, Any]) -> bool:
    return str(data.get("confirm", "")).strip().lower() in _TRUE


def _flag(data: dict[str, Any], key: str) -> bool:
    return str(data.get(key, "")).strip().lower() in _TRUE


def _operator(data: dict[str, Any]) -> str:
    """操作人取当前登录人（OA 会话注入的姓名）；未传时返回空串，交由鉴权显式拒绝。

    历史遗留的固定账号兜底会让漏传 operator 的请求被误判成管理员。
    """
    for key in ("operator_user_name", "operator", "name"):
        value = str(data.get(key) or "").strip()
        if value:
            return value
    return ""


def _identity(data: dict[str, Any]) -> dict[str, str]:
    """OA 登录人的辅助身份键，用于管理员匹配（姓名不在表里时按账号命中）。

    字段缺失或为空时退化为纯姓名匹配，老客户端行为不变。
    """
    return {
        "his_account": str(data.get("his_account") or "").strip(),
        "oa_username": str(data.get("oa_username") or "").strip(),
        "emp_nub": str(data.get("emp_nub") or "").strip(),
    }


def _authorized(store: RehabStore, data: dict[str, Any], *, super_only: bool = False) -> str:
    """写接口统一鉴权：管理员可改数据，仅超级管理员可增删管理员。

    操作人必须由前端按当前登录人传入；未传时不再用固定人名兜底，
    直接按无权限拒绝，避免请求漏传 operator 时被误判成管理员。
    """
    operator = _operator(data)
    if not operator:
        raise RehabError("缺少操作人：请刷新页面后重试（需传入当前登录人）")
    identity = _identity(data)
    if not store.is_admin(operator, **identity):
        raise RehabError(f"操作人「{operator}」不是康复排班管理员")
    if super_only and not store.is_super_admin(operator, **identity):
        raise RehabError("仅超级管理员可新增/删除管理员")
    return operator


def _ok(data: Any, *, format_datetime: bool = False) -> Any:
    """康复排班页面按 YYYY-MM-DD 消费日期，不走旧 RFC 822 序列化。"""
    return ok(data, schema=SCHEMA_COMPACT, format_datetime=format_datetime)


def _handle_exception(exc: Exception) -> Any:
    if isinstance(exc, RehabError):
        # 业务校验失败也记一条 WARNING，便于在业务日志里检索真实原因；
        # 中间件只记 "http_access_failed" 且不含 res，单靠它无法定位。
        logger.warning("rehab_business_failed reason=%s", str(exc))
        return fail(str(exc), schema=SCHEMA_COMPACT)
    if isinstance(exc, (TypeError, ValueError)):
        # 参数格式错误：RehabError 已在上面处理，这里只剩真正的类型转换失败。
        logger.warning("rehab_param_invalid reason=%s: %s", type(exc).__name__, exc)
        return fail("参数格式错误", schema=SCHEMA_COMPACT)
    if isinstance(exc, DatabaseError):
        logger.error("rehab_db_failed reason=%s: %s", type(exc).__name__, exc, exc_info=True)
        return fail("康复排班数据库操作失败", schema=SCHEMA_COMPACT)
    # 未预期异常：带消息 + 完整堆栈，否则日志只有一个类名无法定位。
    logger.error("rehab_request_failed reason=%s: %s", type(exc).__name__, exc, exc_info=True)
    return fail("康复排班服务异常", schema=SCHEMA_COMPACT)


def _params(request: Request) -> dict[str, Any]:
    """GET 取 query，POST 取 JSON body；保持与旧契约 payload 一致的语义。"""
    from ...legacy import payload

    return payload(request)


@router.get("/staff")
def list_staff(request: Request) -> Any:
    try:
        data = _params(request)
        rows = RehabStore(db).list_staff(
            dept_code=data.get("dept_code") or None,
            role=data.get("role") or None,
            name=data.get("name") or data.get("keyword") or None,
        )
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001 - 旧契约统一 code=50000
        return _handle_exception(exc)


@router.post("/staff/import")
def import_staff(request: Request) -> Any:
    try:
        data = _params(request)
        items = data.get("staff") or data.get("rows") or []
        if not isinstance(items, list) or not items:
            raise RehabError("staff 必须是非空数组")
        if not _confirmed(data):
            raise RehabError("导入人员需 confirm=true")
        from .importer import normalize_staff_rows

        store = RehabStore(db)
        operator = _authorized(store, data)
        rows = normalize_staff_rows(items)
        count = store.import_staff(rows, operator=operator)
        return _ok({"imported": count})
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/staff/update")
def update_staff(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise RehabError("修改人员需 confirm=true")
        staff_id = data.get("staff_id")
        if staff_id in (None, ""):
            raise RehabError("staff_id 不能为空")
        store = RehabStore(db)
        operator = _authorized(store, data)
        updated = store.update_staff(
            int(staff_id),
            operator=operator,
            staff_name=data.get("staff_name"),
            his_account=data.get("his_account"),
            dept_code=data.get("dept_code"),
            role=data.get("role"),
            hire_date=data.get("hire_date"),
            leave_date=data.get("leave_date"),
            annual_leave_days=data.get("annual_leave_days"),
        )
        return _ok({"updated": updated, "staff_id": int(staff_id)})
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/staff/delete")
def delete_staff(request: Request) -> Any:
    try:
        data = _params(request)
        if not _confirmed(data):
            raise RehabError("删除人员需 confirm=true")
        staff_id = data.get("staff_id")
        if staff_id in (None, ""):
            raise RehabError("staff_id 不能为空")
        store = RehabStore(db)
        operator = _authorized(store, data)
        store.delete_staff(int(staff_id), operator=operator)
        return _ok({"deleted": 1, "staff_id": int(staff_id)})
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.get("/calendar")
def list_calendar(request: Request) -> Any:
    try:
        data = _params(request)
        start = parse_date(data.get("start_date"), "start_date")
        end = parse_date(data.get("end_date"), "end_date")
        rows = RehabStore(db).list_calendar(start, end)
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.get("/schedule")
def list_schedule(request: Request) -> Any:
    try:
        data = _params(request)
        start = parse_date(data.get("start_date"), "start_date")
        end = parse_date(data.get("end_date"), "end_date")
        staff_raw = data.get("staff_id")
        staff_id = int(staff_raw) if staff_raw not in (None, "") else None
        limit = int(data.get("limit") or 5000)
        rows = RehabStore(db).list_schedule(
            start,
            end,
            dept_code=data.get("dept_code") or None,
            role=data.get("role") or None,
            staff_id=staff_id,
            slot_type=data.get("slot_type") or None,
            limit=limit,
        )
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.get("/schedule/duty-staff")
def duty_staff(request: Request) -> Any:
    """某日某时段当班人员（排班 admin/duty），带岗位身份，供分配弹窗选人。"""
    try:
        data = _params(request)
        if not data.get("cal_date") or not data.get("slot"):
            raise RehabError("cal_date / slot 不能为空")
        rows = RehabStore(db).duty_staff(
            data["cal_date"], data["slot"],
            role=data.get("role") or None,
            dept_code=data.get("dept_code") or None,
        )
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.get("/schedule/week")
def week_board(request: Request) -> Any:
    """按周返回排班矩阵数据：人员纵列 + 7 天 × AM/PM 横列 + 调休汇总。"""
    try:
        data = _params(request)
        start = parse_date(data.get("start_date") or data.get("week_start"), "start_date")
        end = parse_date(data.get("end_date") or data.get("week_end"), "end_date")
        if (end - start).days > 30:
            raise RehabError("周视图区间不能超过 31 天")
        result = RehabStore(db).week_board(
            start,
            end,
            dept_code=data.get("dept_code") or None,
            role=data.get("role") or None,
            name=data.get("name") or data.get("keyword") or None,
            compact=_flag(data, "compact"),
        )
        return _ok(result)
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/schedule/cell")
def edit_cell(request: Request) -> Any:
    """修改/新增/删除单个半天的排班，并联动调休；需 confirm=true。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise RehabError("修改排班需 confirm=true")
        required = ("cal_date", "slot", "staff_id", "dept_code", "role")
        for field in required:
            if data.get(field) in (None, ""):
                raise RehabError(f"{field} 不能为空")
        action = str(data.get("action") or "upsert").strip().lower()
        if action == "upsert" and data.get("slot_type") in (None, ""):
            raise RehabError("slot_type 不能为空")
        store = RehabStore(db)
        operator = _authorized(store, data)
        result = store.set_schedule_cell(
            operator=operator,
            cal_date=data["cal_date"],
            slot=data["slot"],
            staff_id=data["staff_id"],
            slot_type=data.get("slot_type") or "",
            dept_code=data["dept_code"],
            role=data["role"],
            holiday_name=str(data.get("holiday_name") or ""),
            action=action,
        )
        return _ok(result)
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/schedule/copy")
def copy_schedule(request: Request) -> Any:
    """把上一周班表复制到目标周并按新值班重算调休；需 confirm=true。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise RehabError("拷贝排班需 confirm=true")
        store = RehabStore(db)
        operator = _authorized(store, data)
        result = store.copy_week(
            data.get("target_start") or data.get("start_date"),
            operator=operator,
            dept_code=data.get("dept_code") or None,
        )
        return _ok(result)
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.get("/comp-credits")
def list_credits(request: Request) -> Any:
    try:
        data = _params(request)
        staff_raw = data.get("staff_id")
        staff_id = int(staff_raw) if staff_raw not in (None, "") else None
        rows = RehabStore(db).list_credits(staff_id=staff_id, summary=_flag(data, "summary"))
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.get("/admins")
def list_admins(request: Request) -> Any:
    try:
        rows = RehabStore(db).list_admins()
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.get("/me/permissions")
def me_permissions(request: Request) -> Any:
    """当前登录人的康复权限：是否管理员/超级管理员，供前端控制页面与 tab 显隐。"""
    try:
        data = _params(request)
        store = RehabStore(db)
        operator = _operator(data)
        identity = _identity(data)
        is_admin = store.is_admin(operator, **identity)
        is_super = is_admin and store.is_super_admin(operator, **identity)
        return _ok({"operator": operator, "is_admin": is_admin, "is_super": is_super})
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/admin/add")
def add_admin(request: Request) -> Any:
    """仅三位种子超级管理员可新增管理员；新增者一律为普通管理员。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise RehabError("新增管理员需 confirm=true")
        store = RehabStore(db)
        operator = _authorized(store, data, super_only=True)
        name = str(data.get("admin_name") or data.get("name") or "").strip()
        his = str(data.get("his_account") or "").strip()
        store.add_admin(name, his_account=his, operator=operator)
        return _ok({"added": 1, "admin_name": name, "his_account": his, "is_super": False})
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/admin/delete")
def delete_admin(request: Request) -> Any:
    """所有管理员可删除普通管理员；仅超级管理员可新增，种子管理员不可删除。"""
    try:
        data = _params(request)
        if not _confirmed(data):
            raise RehabError("删除管理员需 confirm=true")
        store = RehabStore(db)
        operator = _authorized(store, data)
        name = str(data.get("admin_name") or data.get("name") or "").strip()
        store.delete_admin(name, operator=operator)
        return _ok({"deleted": 1, "admin_name": name})
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.get("/change-log")
def list_change_logs(request: Request) -> Any:
    """数据修改审计记录；按时间倒序，支持日期/类型/操作人/关键字筛选。"""
    try:
        data = _params(request)
        rows = RehabStore(db).list_change_logs(
            start_date=data.get("start_date") or None,
            end_date=data.get("end_date") or None,
            action=data.get("action") or None,
            operator=data.get("operator") or None,
            keyword=data.get("keyword") or None,
            limit=int(data.get("limit") or 200),
        )
        return _ok({"rows": rows, "total": len(rows)})
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/schedule/generate")
def generate(request: Request) -> Any:
    try:
        data = _params(request)
        depts = data.get("dept_codes")
        if isinstance(depts, str):
            depts = [item.strip() for item in depts.split(",") if item.strip()]
        store = RehabStore(db)
        operator = _authorized(store, data)
        summary = run_backfill(
            store,
            data.get("start_date"),
            data.get("end_date"),
            dept_codes=depts,
            dry_run=not _confirmed(data),
            operator=operator,
        )
        return _ok(summary)
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)


@router.post("/history/backfill")
def backfill(request: Request) -> Any:
    try:
        data = _params(request)
        store = RehabStore(db)
        operator = _authorized(store, data)
        summary = run_backfill(
            store,
            data.get("start_date") or "2025-01-01",
            data.get("end_date") or "2027-01-03",
            dry_run=not _confirmed(data),
            operator=operator,
        )
        return _ok(summary)
    except Exception as exc:  # noqa: BLE001
        return _handle_exception(exc)
