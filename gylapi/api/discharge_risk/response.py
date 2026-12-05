"""discharge_risk 域专属旧契约响应（薄适配层）。

旧 ``dr_api_response`` 的字段与全局 ``legacy`` 契约略有差异：
- 成功 ``{"code": 20000, "data": ...}``（**无 res 字段**）
- 失败 ``{"code": 50000, "res": "..."}``（**无 data 字段**，HTTP 200）

响应构造已统一到 :mod:`gylapi.api.legacy`，本模块只选定 ``compact`` schema
并维护域专属异常类型；异常处理器在 ``api/__init__.py`` 随域开关注册，
避免污染全局 handler。
"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from ..legacy import CODE_FAIL, SCHEMA_COMPACT, LegacyBizError, fail, ok


class DrBizError(LegacyBizError):
    """DR 域业务错误：失败响应不带 data 字段。

    继承 LegacyBizError 以便在专属 handler 未注册时仍能被全局 handler 兜底。
    """


def dr_ok(data: Any = None, *, format_datetime: bool = True) -> JSONResponse:
    """DR 成功响应：code + data，无 res 字段。

    ``format_datetime=False`` 时时间字段用 ``str()`` 原样输出（默认 RFC 822）。
    """
    return ok(data, schema=SCHEMA_COMPACT, format_datetime=format_datetime)


async def dr_error_handler(_request: Request, exc: DrBizError) -> JSONResponse:
    """DR 失败响应：code + res，无 data 字段，HTTP 200。"""
    code = exc.code if exc.code else CODE_FAIL
    return fail(exc.message, code, schema=SCHEMA_COMPACT)
