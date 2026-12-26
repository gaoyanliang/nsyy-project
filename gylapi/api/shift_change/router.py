"""shift_change（交接班）域路由。

仅注册可自包含在 gylapi 内的接口；签名工具已接入 ``gylapi.common``
（默认关闭，未配置时明确报错，不会伪造签名成功）。
响应严格保持旧 ``api_response`` 契约：
- 成功 ``{"code": 20000, "data": ...}``（无 res 字段）
- 失败 ``{"code": 50000, "res": "..."}``（无 data 字段，HTTP 200）

17 个路由全部迁移完成；业务层已统一使用 `gylapi.core.db.db` 全局单例，
调度任务在 `task.py`（cron 独立进程自行初始化/关闭连接池）。
"""

from __future__ import annotations

import ast
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ...core.context import get_current_path
from ...core.logging import get_logger
from . import server
from ..legacy import (
    SCHEMA_COMPACT,
    BusinessError,
    payload as _payload,  # 公共参数收集：query + JSON body
    redact_long_digits,
    respond as _legacy_respond,
)

logger = get_logger("gylapi.scs.router")
router = APIRouter(prefix="/scs")

# 业务异常文案中可能夹带患者姓名/住院号/医生标识（如 doctor_sign 的
# "患者 X 信息未完善"、"签名服务器异常 {user_id} {user_name}"）。
# 这里只做**定向脱敏**：保留业务校验文案（旧契约依赖它），仅替换含隐私的片段。
# 完整异常始终先写服务端 error 日志，便于排查。通用长数字打码走公共层。


def _sign_service_reason(exc: Exception) -> str:
    """从 doctor_sign 包装异常里提取签名服务返回的业务原因。

    server.py 以 ``Exception(f'签名服务器异常 {user_id} {user_name}', e)`` 包装，
    内层异常 e 保留在 ``exc.args[1]``，形如：
    ``签名服务返回错误: code=20002, {'code': 20002, 'data': '用户暂未登录'}``。
    这里只取 ``data``/``msg`` 这类业务文案透出给前端（便于用户知悉"未登录"
    等可自助处理的原因），绝不回显外层的云签 user_id / 姓名。
    """
    inner = exc.args[1] if len(exc.args) > 1 else None
    if not isinstance(inner, Exception):
        return ""
    # 新内联签名服务把业务原因放在异常 .reason 上（结构化、不含隐私）；
    # 老 HTTP 服务的文案尾部是 dict repr，保留解析以兼容在途版本。
    structured = getattr(inner, "reason", "")
    if isinstance(structured, str) and structured.strip():
        return structured.strip()
    text = str(inner)
    # SignError 文案尾部是签名服务响应的 dict repr；找不到就说明是连接/配置
    # 类错误（没有业务原因可透出），保持通用文案。
    marker = ", {"
    pos = text.find(marker)
    if pos < 0:
        return ""
    try:
        payload = ast.literal_eval(text[pos + 2 :])
    except (ValueError, SyntaxError):
        return ""
    if not isinstance(payload, dict):
        return ""
    reason = payload.get("data") or payload.get("msg") or ""
    if not isinstance(reason, str):
        return ""
    return reason.strip()


def _public_error(exc: Exception) -> str:
    """生成可安全回给前端的错误文案（保留旧契约的业务文案，定向脱敏隐私）。

    完整异常始终写服务端 error 日志（含 exc 类型与 detail），便于排查；
    面向前端仅替换两类已知隐私片段：
    - ``患者 X, Y 信息未完善...``：X/Y 是患者姓名，整段替换为不含姓名的提示。
    - ``签名服务器异常 {user_id} {user_name}``：去掉云签 id 与姓名，但透出
      签名服务返回的业务原因（如"用户暂未登录"）。
    - 任意 >=8 位连续数字（住院号/工号/身份证片段）统一打码。
    """
    detail = str(exc)
    # 业务可预期错误（校验失败/归档状态/限流/云签业务码）文案已回前端，
    # 服务端不打 ERROR——这类是正常业务反馈，刷 ERROR 只会淹没真故障。
    # 真系统异常（DB/网络/配置/未知错误）仍完整记录原因 + 类型 + path，
    # formatter 自动补 location，便于快速定位。
    if not isinstance(exc, BusinessError):
        path = get_current_path() or "-"
        logger.error(
            "scs_request_failed path=%s exc=%s detail=%s",
            path, type(exc).__name__, detail,
        )

    if "信息未完善" in detail:
        return "患者信息未完善，请完善患者信息后再进行签名"
    if "签名服务器异常" in detail:
        reason = _sign_service_reason(exc)
        if reason and '用户暂未登录' in reason:
            reason = reason.replace('用户暂未登录', '用户暂未登录, 请在云医签中重新登录')
        if reason:
            return f"签名服务器异常：{reason}"
        return "签名服务器异常，请联系管理员"

    # 长数字串打码；其余业务文案（归档/时间窗/参数校验）原样保留。
    return redact_long_digits(detail)


def _respond(action: Callable[[], Any], *, format_datetime: bool = True) -> JSONResponse:
    """SCS 旧契约包装：委托公共骨架，注入本域脱敏与日志上下文。

    响应体与本域原实现逐字段一致：成功 code+data（无 res），
    失败 code+res（无 data，HTTP 200），缺参文案不变。
    ``format_datetime=False`` 时时间字段用 ``str()`` 原样输出（默认 RFC 822）。
    """
    return _legacy_respond(
        action,
        schema=SCHEMA_COMPACT,
        sanitizer=_public_error,
        logger=logger,
        log_event="scs_missing_parameter",
        format_datetime=format_datetime,
    )


@router.api_route("/delete_shift_data", methods=["POST", "GET"])
def delete_shift_data(request: Request) -> JSONResponse:
    return _respond(lambda: server.delete_shift_data(_payload(request).get("record_id")))


@router.api_route("/shift_data", methods=["POST", "GET"])
def query_shift_change_date(request: Request) -> JSONResponse:
    return _respond(lambda: server.query_shift_change_date(_payload(request)))


@router.api_route("/shift_data_by_key", methods=["POST", "GET"])
def shift_data_by_key(request: Request) -> JSONResponse:
    return _respond(lambda: server.query_shift_change_date_by_key(_payload(request)))


@router.api_route("/new_shift_data", methods=["POST", "GET"])
def new_shift_data(request: Request) -> JSONResponse:
    return _respond(lambda: server.update_shift_change_data(_payload(request)))


@router.api_route("/update_patient_count", methods=["POST", "GET"])
def update_patient_count(request: Request) -> JSONResponse:
    return _respond(lambda: server.update_patient_count(_payload(request)))


@router.api_route("/new_shift_bed_data", methods=["POST", "GET"])
def new_shift_bed_data(request: Request) -> JSONResponse:
    return _respond(lambda: server.update_shift_change_bed_data(_payload(request)))


@router.api_route("/query_shift_config", methods=["POST", "GET"])
def query_shift_config(request: Request) -> JSONResponse:
    payload = _payload(request)
    dept_id = payload.get("dept_id")
    return _respond(lambda: server.query_shift_config(dept_id=dept_id))


@router.api_route("/shift_config", methods=["POST", "GET"])
def shift_config(request: Request) -> JSONResponse:
    return _respond(lambda: server.create_or_update_shift_config(_payload(request)))


@router.api_route("/shift_info", methods=["POST", "GET"])
def get_shift_info(request: Request) -> JSONResponse:
    return _respond(lambda: server.query_shift_info(_payload(request)))


@router.api_route("/fourth_surgery", methods=["POST", "GET"])
def query_fourth_surgery(request: Request) -> JSONResponse:
    payload = _payload(request)
    return _respond(
        lambda: server.fourth_surgery(payload.get("start_date"), payload.get("end_date"), payload.get("shift_type"))
    )


@router.api_route("/shift_change_report", methods=["POST", "GET"])
def report(request: Request) -> JSONResponse:
    payload = _payload(request)
    return _respond(
        lambda: server.shift_change_report(
            payload.get("start_date"), payload.get("end_date"), payload.get("shift_type")
        )
    )


@router.post("/query_patient_info")
def patient_info(request: Request) -> JSONResponse:
    return _respond(lambda: server.query_patient_info(_payload(request).get("zhuyuanhao")))


@router.api_route("/fetch_doctor_title", methods=["POST", "GET"])
def doctor_title() -> JSONResponse:
    # 旧路由调用后不返回数据，api_response 包装为 {"code":20000,"data":{}}
    return _respond(lambda: server.fetch_doctor_title())


@router.api_route("/dept_list", methods=["POST", "GET"])
def dept_list(request: Request) -> JSONResponse:
    payload = _payload(request)
    return _respond(lambda: server.dept_list(payload.get("dept_type", 1)))


@router.post("/vip_list")
def vip_list() -> JSONResponse:
    return _respond(
        lambda: {"dept_list": [722, 655, 2246, 10000, 2586], "pers_list": [9926, 110100]}
    )


@router.post("/sign")
def sign(request: Request) -> JSONResponse:
    # 老系统仅 POST；签名服务未启用时抛 SignError，_respond 转 code=50000 且不落库。
    return _respond(lambda: server.save_shift_info(_payload(request)))


@router.post("/refresh_shift_data")
def refresh_shift_data(request: Request) -> JSONResponse:
    """触发交接班刷新。

    - 默认（``GYL_SCS_REFRESH_ASYNC=false``）：同步执行，保持旧契约。
    - 开启后台化：投递 Redis 队列立即返回 task_id，前端用
      ``/refresh_shift_data_status`` 轮询，避免撞 gunicorn 60s 超时。
    """
    from ...core.config import get_settings

    payload = _payload(request)
    if get_settings().scs_refresh_async:
        from .refresh_queue import enqueue_refresh

        return _respond(lambda: {"task_id": enqueue_refresh(payload), "status": "queued"})

    from . import task

    return _respond(lambda: task.single_run_shift_change(payload))


@router.get("/refresh_shift_data_status")
def refresh_shift_data_status(task_id: str) -> JSONResponse:
    """查询后台刷新任务状态（仅异步模式有意义）。"""
    from .refresh_queue import get_task_status

    def _lookup() -> dict[str, Any]:
        status = get_task_status(task_id)
        if status is None:
            raise KeyError(f"task_id {task_id} not found")
        return status

    return _respond(_lookup)
