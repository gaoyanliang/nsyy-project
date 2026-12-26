"""GYL 服务的请求上下文与访问日志中间件。

采用纯 ASGI 实现，避免 BaseHTTPMiddleware 在流式响应/后台任务上的已知问题。
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Awaitable, Callable, MutableMapping
from urllib.parse import parse_qsl

from .core.context import (
    new_request_id,
    reset_current_path,
    reset_request_id,
    set_current_path,
    set_request_id,
)
from .core.exception import ErrorCode, build_error_payload
from .core.logging import get_logger, is_ignored_probe_path
from .core.metrics import get_counter, get_histogram, is_available

# HTTP 层指标沿用历史名 gylapi_http_*（Grafana / 既有告警依赖它）。
REQUESTS_TOTAL = get_counter(
    "gylapi_http_requests_total",
    "HTTP 请求总数（按方法、路由、状态码统计）",
    ["method", "route", "status"],
    display_name="HTTP 请求总数",
    description="按请求方法、路由和响应状态码统计的 HTTP 请求次数",
    unit="次",
    module="http",
)
REQUEST_DURATION = get_histogram(
    "gylapi_http_request_duration_seconds",
    "HTTP 请求耗时（秒）",
    ["method", "route"],
    display_name="HTTP 请求耗时",
    description="按方法和路由统计的接口处理耗时分布，用于计算 P50/P95/P99",
    unit="秒",
    module="http",
)
# 旧契约业务失败：HTTP 恒为 200，失败体现在 body 的 code=50000，
# 仅靠 http_requests_total 的 status 标签无法发现。这里单独统计，供告警使用。
BUSINESS_FAILURE_TOTAL = get_counter(
    "gylapi_business_failure_total",
    "旧契约业务失败数（HTTP 200 但 body code=50000）",
    ["method", "route"],
    display_name="业务失败数",
    description="按方法和路由统计 code=50000 的旧契约业务失败次数，用于告警",
    unit="次",
    module="http",
)
_METRICS_ENABLED = is_available()

# 业务失败判定只需解析响应体开头的 {"code":...}，保留前 4KB 足够，
# 避免大响应体（列表/导出）被整体缓存进内存。
_CODE_PARSE_LIMIT = 4 * 1024
_CODE_FAIL = 50000  # 与 api.legacy.CODE_FAIL 一致；此处避免 core 依赖 api 层
# 业务可预期错误的内部标记头（与 api.legacy.EXPECTED_FAILURE_HEADER 一致）。
# 带此头的 code=50000 响应表示前端已有明确反馈，跳过 http_access_failed；
# 该头在 send_wrapper 里从对外响应移除，不暴露给客户端。
_EXPECTED_FAILURE_HEADER = b"x-gyl-expected-failure"


def _is_business_failure(body: bytes) -> bool:
    """响应体 code=50000 判定；非 JSON / 解析失败一律视为非业务失败。"""
    if not body:
        return False
    try:
        payload = json.loads(body)
    except Exception:  # noqa: BLE001 - 非 JSON 响应（文件/文本）不参与判定
        return False
    return isinstance(payload, dict) and payload.get("code") == _CODE_FAIL


def _business_message(body: bytes) -> str:
    """提取业务失败文案（compact/full 契约的 ``res`` 字段）。

    访问日志此前只有 ``business_code=50000``，看不出报的是什么错；
    把响应里返回给前端的 res 原文一并记进失败访问日志，排障时一行即可定位。
    文案由各域 handler 生成，此处不改写；敏感键脱敏交给 formatter 的 _sanitize。
    """
    if not body:
        return ""
    try:
        payload = json.loads(body)
    except Exception:  # noqa: BLE001 - 非 JSON 响应无文案
        return ""
    if not isinstance(payload, dict) or payload.get("code") != _CODE_FAIL:
        return ""
    return str(payload.get("res", ""))


def _record_business_failure(method: str, route: str, body: bytes) -> None:
    """解析响应体 code=50000 时给业务失败计数器 +1；任何异常都旁路。

    旧契约所有响应（含失败）都是 HTTP 200，光看 status 标签看不到失败，
    这条指标专门补上这个盲区，便于 Prometheus 告警。
    """
    if not body or not _METRICS_ENABLED:
        return
    try:
        if _is_business_failure(body):
            BUSINESS_FAILURE_TOTAL.labels(method, route).inc()
    except Exception:  # noqa: BLE001 - 指标旁路
        pass

_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
logger = get_logger("gylapi.access")
error_logger = get_logger("gylapi.error")

# 访问日志里的 User-Agent 默认压成短标识：完整 UA 串对排查几乎无用，
# 却让每行日志都拖着 120+ 字符。GYL_LOG_ACCESS_UA=full 可恢复完整串。
_UA_TOKEN = re.compile(r"(Edg|Chrome|Firefox|Safari|MSIE|MicroMessenger|PostmanRuntime|curl|python-requests)/?([\d.]*)", re.I)


def _ua_label(user_agent: str) -> str:
    mode = os.getenv("GYL_LOG_ACCESS_UA", "short").strip().lower()
    if mode == "full":
        return user_agent
    if mode == "off":
        return ""
    match = _UA_TOKEN.search(user_agent)
    if not match:
        return user_agent[:40] if user_agent else ""
    return f"{match.group(1).lower()}/{match.group(2)}" if match.group(2) else match.group(1).lower()


# 访问日志是否打印入参：默认 on（用户可读排查用），off 完全关掉。
# body 最多缓存 8KB、文本截断 800 字符，避免一次大文件上传把日志撑爆。
# 字段顺序用 dict 保持，输出走 formatter 的 _compact。
_MAX_ACCESS_BODY_BYTES = 8 * 1024


def _body_logging_enabled() -> bool:
    return os.getenv("GYL_LOG_ACCESS_BODY", "on").strip().lower() not in {
        "off", "false", "0", "no",
    }


def _build_access_params(query_string: bytes, body_chunks: list[bytes]) -> dict[str, Any] | None:
    """把 query string + JSON body 合成原始入参字典；无内容返回 None。"""
    params: dict[str, Any] = {}
    if query_string:
        try:
            params.update(dict(parse_qsl(query_string.decode("utf-8", "replace"))))
        except Exception:  # noqa: BLE001 - query 解析失败不应影响访问日志
            pass
    raw_body = b"".join(body_chunks)[:_MAX_ACCESS_BODY_BYTES]
    if raw_body:
        try:
            decoded = json.loads(raw_body.decode("utf-8", "replace"))
            if isinstance(decoded, dict):
                params.update(decoded)
            else:
                params["body"] = decoded
        except Exception:  # noqa: BLE001 - 非 JSON body（表单/二进制）只记长度
            params["body"] = f"<non-json {len(raw_body)}B>"
    if not params:
        return None
    return params


_Scope = MutableMapping[str, Any]
_Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
_Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]


class RequestContextMiddleware:
    """生成/透传 X-Request-Id，记录访问日志，脱敏处理未捕获异常。"""

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: _Scope, receive: _Receive, send: _Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        raw_request_id = headers.get(b"x-request-id")
        request_id = raw_request_id.decode("latin-1") if raw_request_id else ""
        if not _SAFE_REQUEST_ID.fullmatch(request_id):
            request_id = new_request_id()

        token = set_request_id(request_id)
        # 把当前路径放进 contextvar，业务日志（如脱敏异常文案）可直接读取，
        # 无需在每个路由签名里透传 request。注意这里只有原始 path（路由模板
        # 要匹配后才有），但对定位接口已足够。
        path_token = set_current_path(scope.get("path", ""))
        started = time.perf_counter()
        status_code = 500
        response_started = False
        had_exception = False
        expected_failure = False  # 业务可预期错误：前端已有反馈，跳过失败访问日志

        # 旁路记录请求体：只在开关打开且 body 未超阈值时缓存分片，
        # 转发给下游的 message 原样返回，不改变 FastAPI 对 body 的消费语义。
        body_chunks: list[bytes] = []
        cached_body_bytes = 0
        # 业务失败判定用的响应体前缀（只留前 4KB），同样不改变响应语义。
        response_prefix = bytearray()

        async def receive_wrapper() -> MutableMapping[str, Any]:
            nonlocal cached_body_bytes
            message = await receive()
            if _body_logging_enabled() and message["type"] == "http.request":
                chunk = message.get("body", b"")
                if cached_body_bytes < _MAX_ACCESS_BODY_BYTES:
                    body_chunks.append(chunk)
                    cached_body_bytes += len(chunk)
            return message

        async def send_wrapper(message: MutableMapping[str, Any]) -> None:
            nonlocal status_code, response_started, expected_failure
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                response_started = True
                raw_headers = message.get("headers", [])
                # 业务可预期错误带内部标记头：记录后从对外响应移除，前端看不到。
                expected_failure = any(
                    key.lower() == _EXPECTED_FAILURE_HEADER for key, _ in raw_headers
                )
                message_headers = [
                    (key, value)
                    for key, value in raw_headers
                    if key.lower() not in (b"x-request-id", _EXPECTED_FAILURE_HEADER)
                ]
                message_headers.append((b"x-request-id", request_id.encode("latin-1")))
                message["headers"] = message_headers
            elif (
                message["type"] == "http.response.body"
                and len(response_prefix) < _CODE_PARSE_LIMIT
            ):
                chunk = message.get("body", b"")
                response_prefix.extend(chunk[: _CODE_PARSE_LIMIT - len(response_prefix)])
            await send(message)

        try:
            await self.app(scope, receive_wrapper, send_wrapper)
        except Exception:
            had_exception = True
            error_logger.exception(
                "unhandled_exception",
                extra={
                    "event": "unhandled_exception",
                    "method": scope.get("method", ""),
                    "path": scope.get("path", ""),
                },
            )
            if not response_started:
                body = json.dumps(
                    build_error_payload(
                        ErrorCode.INTERNAL_ERROR, "服务内部错误"
                    ),
                    ensure_ascii=False,
                ).encode("utf-8")
                await send_wrapper(
                    {
                        "type": "http.response.start",
                        "status": 500,
                        "headers": [(b"content-type", b"application/json; charset=utf-8")],
                    }
                )
                await send_wrapper(
                    {"type": "http.response.body", "body": body, "more_body": False}
                )
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            route_obj = scope.get("route")
            route_label = getattr(route_obj, "path", None) or "unmatched"
            if _METRICS_ENABLED:
                try:
                    REQUESTS_TOTAL.labels(
                        scope.get("method", ""), route_label, str(status_code)
                    ).inc()
                    REQUEST_DURATION.labels(
                        scope.get("method", ""), route_label
                    ).observe(duration_ms / 1000.0)
                except Exception:  # noqa: BLE001 - 指标旁路，不影响响应
                    pass
                _record_business_failure(
                    scope.get("method", ""), route_label, bytes(response_prefix)
                )
            # 只在异常请求时打访问日志（HTTP >=400 / 业务 code=50000 / 未捕获异常），
            # 成功请求完全静默，避免正常流量淹没问题；指标统计不受影响。
            # 业务可预期错误（expected 标记）前端已有明确反馈，跳过 WARNING，
            # 否则同一失败会在业务层与访问日志各打一条，淹没真故障。
            # 字段只留排障必要项：client_ip/user_agent/request_id/env/pid 不再打印。
            business_failed = _is_business_failure(bytes(response_prefix))
            failed = had_exception or status_code >= 400 or business_failed
            if (
                failed
                and not expected_failure
                and not is_ignored_probe_path(scope.get("path", ""))
            ):
                access_extra: dict[str, Any] = {
                    "event": "http_access_failed",
                    "method": scope.get("method", ""),
                    "path": scope.get("path", ""),
                    "status": status_code,
                    "duration_ms": duration_ms,
                }
                if business_failed:
                    access_extra["business_code"] = _CODE_FAIL
                    # 把业务失败文案直接带进访问日志，一行就能看到报的什么错，
                    # 不必再和 rehab_*_failed 业务日志按 request_id 对照。
                    access_extra["business_msg"] = _business_message(bytes(response_prefix))
                if _body_logging_enabled():
                    params = _build_access_params(scope.get("query_string", b""), body_chunks)
                    if params is not None:
                        access_extra["params"] = params
                logger.warning("http_access_failed", extra=access_extra)
            reset_current_path(path_token)
            reset_request_id(token)
