"""GYL 服务统一异常响应。

所有错误响应体结构固定为：

    {
      "error": {
        "code": "validation_error",
        "message": "请求参数校验失败",
        "request_id": "xxx",
        "details": [...]          # 仅校验错误等需要字段级信息时存在
      }
    }

原则：
- 5xx 不回显异常原文，message 固定为通用文案，完整栈只写日志。
- 请求校验错误不回传 input 原始值，避免把口令等敏感输入反射给客户端。
- 所有响应都带 X-Request-Id 头和 body 中的 request_id，便于链路追踪。
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .context import get_request_id
from .logging import get_logger, is_ignored_probe_path

error_logger = get_logger("gylapi.error")


class ErrorCode:
    BAD_REQUEST = "bad_request"
    UNAUTHORIZED = "unauthorized"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    METHOD_NOT_ALLOWED = "method_not_allowed"
    CONFLICT = "conflict"
    VALIDATION_ERROR = "validation_error"
    RATE_LIMITED = "rate_limited"
    INTERNAL_ERROR = "internal_server_error"
    SERVICE_UNAVAILABLE = "service_unavailable"


_STATUS_TO_CODE = {
    400: ErrorCode.BAD_REQUEST,
    401: ErrorCode.UNAUTHORIZED,
    403: ErrorCode.FORBIDDEN,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.METHOD_NOT_ALLOWED,
    409: ErrorCode.CONFLICT,
    422: ErrorCode.VALIDATION_ERROR,
    429: ErrorCode.RATE_LIMITED,
    500: ErrorCode.INTERNAL_ERROR,
    502: ErrorCode.SERVICE_UNAVAILABLE,
    503: ErrorCode.SERVICE_UNAVAILABLE,
    504: ErrorCode.SERVICE_UNAVAILABLE,
}

_STATUS_TO_MESSAGE = {
    400: "请求参数错误",
    401: "未认证",
    403: "无权限",
    404: "资源不存在",
    405: "方法不允许",
    409: "资源冲突",
    422: "请求参数校验失败",
    429: "请求过于频繁",
    500: "服务内部错误",
    502: "上游服务错误",
    503: "服务暂不可用",
    504: "上游服务超时",
}


def code_for_status(status: int) -> str:
    if status in _STATUS_TO_CODE:
        return _STATUS_TO_CODE[status]
    return ErrorCode.INTERNAL_ERROR if status >= 500 else ErrorCode.BAD_REQUEST


def message_for_status(status: int) -> str:
    return _STATUS_TO_MESSAGE.get(status, "请求失败")


def build_error_payload(
    code: str,
    message: str,
    details: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {
        "code": code,
        "message": message,
        "request_id": get_request_id(),
    }
    if details is not None:
        error["details"] = details
    return {"error": error}


def error_response(
    status: int,
    code: str,
    message: str,
    details: list[dict[str, Any]] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    response_headers = dict(headers or {})
    response_headers["X-Request-Id"] = get_request_id()
    return JSONResponse(
        status_code=status,
        content=build_error_payload(code, message, details),
        headers=response_headers,
    )


async def http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    status = int(exc.status_code)
    code = code_for_status(status)
    detail = exc.detail
    message = (
        detail
        if isinstance(detail, str) and 0 < len(detail) <= 500
        else message_for_status(status)
    )
    # 浏览器/DevTools 自动探测（com.chrome.devtools.json、*.css.map 等）必然 404，
    # 不记 http_error；响应与指标不受影响。
    if not is_ignored_probe_path(request.url.path):
        error_logger.info(
            "http_error",
            extra={
                "event": "http_error",
                "status": status,
                "code": code,
                "method": request.method,
                "path": request.url.path,
                "detail": detail if isinstance(detail, str) else "",
            },
        )
    return error_response(status, code, message, headers=exc.headers)


async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    details: list[dict[str, Any]] = []
    for item in exc.errors():
        location = [str(part) for part in item.get("loc", ()) if part != "body"]
        details.append(
            {
                "field": ".".join(location),
                "message": str(item.get("msg", "")),
            }
        )
    error_logger.info(
        "validation_error",
        extra={
            "event": "validation_error",
            "method": request.method,
            "path": request.url.path,
            "fields": [item["field"] for item in details],
        },
    )
    return error_response(
        422, ErrorCode.VALIDATION_ERROR, message_for_status(422), details
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    error_logger.exception(
        "unhandled_exception",
        extra={
            "event": "unhandled_exception",
            "method": request.method,
            "path": request.url.path,
        },
    )
    return error_response(500, ErrorCode.INTERNAL_ERROR, message_for_status(500))


def install_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    # FastAPI 会把该 handler 交给最外层 ServerErrorMiddleware；
    # 同时 middleware.py 也复用 build_error_payload，保证两条路径响应一致。
    app.add_exception_handler(Exception, unhandled_exception_handler)
