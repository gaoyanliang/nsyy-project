"""旧系统响应契约适配（各业务域共用的公共层）。

旧 Flask 各接口有两套字段形态，迁移期必须逐字段保持，前端才无需改动：

- ``full``（app_version）：成功 ``{"code":20000,"res":"...","data":...}``；
  失败 ``{"code":50000,"res":"...","data":""}``。
- ``compact``（discharge_risk / shift_change）：成功 ``{"code":20000,"data":...}``
  （无 res）；失败 ``{"code":50000,"res":"..."}``（无 data）。

两者都是 **HTTP 200**。本模块统一承载参数收集、响应构造、错误脱敏与
调用包装骨架；业务域只决定用哪种 schema、以及自己的脱敏文案规则。

约定：
- ``ok`` / ``fail`` 默认 ``schema=SCHEMA_FULL``，保持 app_version 既有调用不变。
- ``payload`` 合并 query string 与 :mod:`api.body` 中间件缓存的 JSON body。
- ``respond`` 是 ``_respond(lambda: ...)`` 风格路由的通用骨架；异常文案可由
  域提供的 ``sanitizer`` 定制，完整异常由 sanitizer 负责写服务端日志。
- ``format_datetime=True``（默认）把 datetime/date 序列化为 RFC 822（对齐老
  Flask jsonify）；传 ``False`` 则用 Python ``str()`` 原样输出（如
  ``2026-12-03 00:00:00``）。仅影响时间类型，Decimal/UUID 行为不变。
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from email.utils import format_datetime as _http_date  # 避免与 format_datetime 开关参数同名遮蔽
from typing import Any, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

CODE_OK = 20000
CODE_FAIL = 50000


# ---------------------------------------------------------------------------
# 与老 Flask jsonify 对齐的序列化
# ---------------------------------------------------------------------------

def _legacy_json_default(value: Any, *, format_datetime: bool = True) -> Any:
    """复刻 Flask ``DefaultJSONProvider.default``，保持旧契约的时间/数值格式。

    老系统用 ``flask.jsonify`` 返回响应：datetime/date 走 ``http_date``
    （RFC 822，如 ``Thu, 03 Dec 2026 08:00:00 GMT``），Decimal/UUID 转字符串。
    FastAPI 默认 ``JSONResponse`` 用 ``json.dumps`` 不支持这些类型，一旦 DB
    行里含 DATE/DATETIME 列就会 500。这里对齐老行为，避免契约漂移。

    ``format_datetime=False`` 时时间字段改用 ``str(value)``（如
    ``2026-12-03 00:00:00``），供明确需要非旧契约格式的调用方按需开启。

    标准库 ``email.utils.format_datetime(usegmt=True)`` 与 Werkzeug ``http_date``
    等价（含丢弃微秒的行为），故不引入 Flask/Werkzeug 依赖。
    """
    if isinstance(value, date):  # datetime 是 date 子类，一并覆盖
        if not format_datetime:
            return str(value)
        dt = value if isinstance(value, datetime) else datetime(value.year, value.month, value.day)
        if dt.tzinfo is None:  # old Flask treats naive datetime as UTC via http_date
            dt = dt.replace(tzinfo=timezone.utc)
        return _http_date(dt, usegmt=True)
    if isinstance(value, (Decimal, uuid.UUID)):
        return str(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


class LegacyJSONResponse(JSONResponse):
    """用老 Flask 序列化规则渲染 JSON 的响应类。

    ``format_datetime`` 由响应构造时传入，控制时间字段是否按 RFC 822 格式化。
    """

    def __init__(self, content: Any, *args: Any, format_datetime: bool = True, **kwargs: Any) -> None:
        self._format_datetime = format_datetime
        super().__init__(content, *args, **kwargs)

    def render(self, content: Any) -> bytes:
        return json.dumps(
            content,
            ensure_ascii=False,
            allow_nan=False,
            indent=None,
            separators=(",", ":"),
            default=lambda value: _legacy_json_default(value, format_datetime=self._format_datetime),
        ).encode("utf-8")

SCHEMA_FULL = "full"
SCHEMA_COMPACT = "compact"


class BusinessError(Exception):
    """业务可预期错误：前端已拿到明确文案反馈，服务端无需 ERROR/WARNING 日志。

    仅作为"可预期失败"的标记，不改变旧契约响应：``respond`` 捕获它时把失败
    标记为 expected，sanitizer 与 middleware 据此跳过重复日志；真正的系统
    异常（DB/网络/配置/未知错误）不带此标记，仍按 ERROR 记录原因与位置。
    允许携带额外 args（如签名包装异常的内层异常），供域 sanitizer 提取业务原因。
    """


# 内部标记响应头：middleware 识别后跳过 http_access_failed，并在对外响应里移除。
EXPECTED_FAILURE_HEADER = "x-gyl-expected-failure"


class LegacyBizError(Exception):
    """业务错误：携带旧契约的失败文案。"""

    def __init__(self, message: str, code: int = CODE_FAIL) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


# ---------------------------------------------------------------------------
# 参数收集
# ---------------------------------------------------------------------------

def payload(request: Request) -> dict[str, Any]:
    """合并 query string 与 JSON body，对齐旧 api_response 的参数收集。

    BodyCaptureMiddleware 已把请求体缓存到 ``request.state.json_body``；
    query 先写入、body 后写入，同名键以 body 为准（与 SCS 旧行为一致）。
    """
    data: dict[str, Any] = dict(request.query_params)
    body = getattr(request.state, "json_body", None)
    if isinstance(body, dict):
        data.update(body)
    return data


# ---------------------------------------------------------------------------
# 响应构造
# ---------------------------------------------------------------------------

def ok(
    data: Any = None,
    res: str = "",
    *,
    schema: str = SCHEMA_FULL,
    format_datetime: bool = True,
) -> JSONResponse:
    """成功响应，字段顺序与旧系统 jsonify 一致。

    compact schema 不带 res 字段（DR / SCS 的旧契约）。
    ``format_datetime=False`` 时时间字段用 ``str()`` 原样输出。
    """
    content: dict[str, Any]
    if schema == SCHEMA_COMPACT:
        content = {"code": CODE_OK, "data": data if data is not None else {}}
    else:
        content = {"code": CODE_OK, "res": res, "data": data if data is not None else {}}
    return LegacyJSONResponse(status_code=200, content=content, format_datetime=format_datetime)


def fail(
    message: str,
    code: int = CODE_FAIL,
    *,
    schema: str = SCHEMA_FULL,
    format_datetime: bool = True,
    expected: bool = False,
) -> JSONResponse:
    """失败响应：旧契约用 50000 + HTTP 200。

    compact schema 不带 data 字段（DR / SCS 的旧契约）；full schema 保留 data=""。
    ``format_datetime`` 仅为签名一致性透传（失败文案一般不含时间字段）。
    ``expected=True`` 表示业务可预期错误：加内部标记头供 middleware 跳过重复的
    失败访问日志，该头会被 middleware 从对外响应中移除，不改变旧契约字段。
    """
    content: dict[str, Any]
    if schema == SCHEMA_COMPACT:
        content = {"code": code, "res": message}
    else:
        content = {"code": code, "res": message, "data": ""}
    response = LegacyJSONResponse(
        status_code=200, content=content, format_datetime=format_datetime
    )
    if expected:
        response.headers[EXPECTED_FAILURE_HEADER] = "1"
    return response


# ---------------------------------------------------------------------------
# 通用脱敏
# ---------------------------------------------------------------------------

_ID_LIKE = re.compile(r"(?<!\d)\d{8,}(?!\d)")  # 住院号/工号/身份证片段


def redact_long_digits(text: str) -> str:
    """把 >=8 位连续数字（住院号/工号等）打码，其余文案原样保留。"""
    return _ID_LIKE.sub("********", text)


# ---------------------------------------------------------------------------
# 调用包装骨架
# ---------------------------------------------------------------------------

def respond(
    action: Callable[[], Any],
    *,
    schema: str = SCHEMA_COMPACT,
    sanitizer: Callable[[Exception], str] | None = None,
    logger: Any | None = None,
    log_event: str = "missing_parameter",
    format_datetime: bool = True,
) -> JSONResponse:
    """统一包装旧契约响应；异常不上报栈，文案可由域定制脱敏。

    - ``KeyError`` 视为缺参，固定回 ``Missing parameter: <key>``（旧契约文案）；
      前端已能据此反馈，服务端只记 DEBUG 级，不污染 ERROR/WARNING。
    - ``BusinessError`` 是业务可预期错误（校验失败/限流/业务码），文案交前端；
      不打 ERROR、跳过失败访问日志（响应带 expected 标记）。
    - 其他异常（系统/未知错误）交给 ``sanitizer`` 生成前端文案；未传时退化为
      ``str(exc)``。完整异常与脱敏细节由 sanitizer 负责记录，本函数不重复写日志。
    - ``format_datetime`` 透传给响应构造，控制时间字段序列化格式。
    """
    try:
        result = action()
        # 序列化也纳入 try：老 api_response 的 jsonify(...) 在 try 内，
        # 响应体含不可序列化对象时返回 code=50000，而非 500 + traceback。
        return ok(result, schema=schema, format_datetime=format_datetime)
    except KeyError as exc:
        key = exc.args[0] if exc.args else "?"
        if logger is not None:
            logger.debug("%s key=%s", log_event, key)
        return fail(
            f"Missing parameter: {key}",
            schema=schema,
            format_datetime=format_datetime,
            expected=True,
        )
    except BusinessError as exc:
        # 业务可预期错误：文案交前端，sanitizer 不会打 ERROR；响应带 expected 标记。
        message = sanitizer(exc) if sanitizer is not None else str(exc)
        return fail(message, schema=schema, format_datetime=format_datetime, expected=True)
    except Exception as exc:  # noqa: BLE001 - 旧契约失败回文案，但必须脱敏
        message = sanitizer(exc) if sanitizer is not None else str(exc)
        return fail(message, schema=schema, format_datetime=format_datetime)


def install_legacy_error_handler(app: FastAPI) -> None:
    """注册业务异常处理器，统一转 full 旧契约响应。"""
    # 注意：DrBizError 子类会在域开关注册时覆盖为 compact handler，这里保持 full 默认。
    async def _handler(_request: Request, exc: LegacyBizError) -> JSONResponse:
        return fail(exc.message, exc.code)

    app.add_exception_handler(LegacyBizError, _handler)
