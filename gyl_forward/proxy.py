"""转发引擎：精确命中已迁移路由 → 转发到 gylapi，否则原样交还老 Flask。

降级策略（用户确认的"安全回退"）：
- 连接阶段失败（DNS / 连接拒绝 / ConnectTimeout）：确认新服务未处理请求 → 回退老实现。
- 新服务 404：说明对应域 flag 未开或路由未注册 → 回退老实现。
- 读超时：新服务可能已写入一半 → 不回退，返回 504，避免双写。
- 新服务 5xx / 其他 4xx：不回退，原样透传。
- 未知异常：不回退，返回 502。

Flask ``before_request`` 返回 None 表示继续走老视图（即"回退"）；
返回 Response 表示短路（即"已由新服务承载"）。
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit

import requests
from flask import Response, g as flask_g, request as flask_request

from . import config
from .rules import ForwardRule, match_rule, to_upstream_path

logger = logging.getLogger("gyl_forward")

_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _log_value(value: object) -> str:
    """决策日志字段压成单行，避免异常路径中的换行破坏检索。"""
    text = " ".join(str(value).split())
    return text if len(text) <= 160 else text[:159] + "…"


def route_trace(event: str, **fields: object) -> None:
    """路由决策日志：默认 DEBUG；GYL_FORWARD_TRACE=true 时提升到 INFO。

    每次请求进入转发钩子都会打一条，明确回答"这个请求到底走了哪条路由"：
    - event=legacy_not_in_whitelist / legacy_master_off / legacy_domain_off /
      forward / fallback_to_legacy / gateway_error
    - request_id 固定排在 event 之后，便于用同一 ID 串联新旧服务日志。
    - endpoint 为 Flask 实际匹配的视图函数；upstream 为转发目标路径。
    不打印 body / Cookie / Authorization，避免敏感信息入日志。
    """
    level = logging.INFO if config.trace_enabled() else logging.DEBUG
    if not logger.isEnabledFor(level):
        return

    values = dict(fields)
    request_id = values.pop("request_id", "")
    if not request_id:
        try:
            request_id = getattr(flask_g, "gyl_request_id", "")
        except RuntimeError:  # 非请求上下文直接调用时保持无 ID
            request_id = ""

    parts = ["event=" + _log_value(event)]
    if request_id:
        parts.append("request_id=" + _log_value(request_id))
    parts.extend(f"{key}={_log_value(value)}" for key, value in values.items())
    logger.log(level, "route_decision %s", " ".join(parts))

_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
# 请求侧额外丢弃：Host 由 requests 按目标地址重建；Content-Length 由 requests 重算；
# Accept-Encoding 交给 requests 处理；X-Forwarded-* / X-Real-Ip 不接受入站注入；
# X-Request-Id 由本层统一生成或校验后透传。
_REQUEST_DROP = _HOP_BY_HOP | {
    "host",
    "content-length",
    "accept-encoding",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
    "x-request-id",
}
_RESPONSE_DROP = _HOP_BY_HOP | {"content-encoding", "content-length", "transfer-encoding"}


@dataclass(frozen=True)
class UpstreamResult:
    """转发结果。action ∈ {forwarded, fallback, error}。"""

    action: str
    request_id: str
    status: int | None = None
    headers: tuple[tuple[str, str], ...] = ()
    body: bytes = b""
    reason: str = ""
    duration_ms: float = 0.0


# 连接池复用；超时由调用点显式传入，max_retries=0 避免写接口被自动重试造成双写。
SESSION = requests.Session()
_ADAPTER = requests.adapters.HTTPAdapter(pool_connections=20, pool_maxsize=50, max_retries=0)
SESSION.mount("http://", _ADAPTER)
SESSION.mount("https://", _ADAPTER)


def _error_body(message: str) -> bytes:
    """网关错误沿用老系统 JSON 契约，避免前端解析失败。"""
    return json.dumps(
        {"code": 50000, "res": message, "data": ""}, ensure_ascii=False
    ).encode("utf-8")


def _request_id(inbound: str) -> str:
    if inbound and _SAFE_REQUEST_ID.fullmatch(inbound):
        return inbound
    return _new_id()


def _new_id() -> str:
    from uuid import uuid4

    return uuid4().hex


def _valid_base(base: str) -> bool:
    try:
        parts = urlsplit(base)
    except ValueError:
        return False
    return (
        parts.scheme in {"http", "https"}
        and bool(parts.netloc)
        and not parts.username
        and not parts.password
        and not parts.query
        and not parts.fragment
    )


def _filter_headers(
    headers: Mapping[str, str], drop: frozenset[str] | set[str]
) -> dict[str, str]:
    # requests 要求 headers 为 mapping；返回 dict 而非 list，否则真实调用会抛
    # AttributeError: 'list' object has no attribute 'items'。
    return {key: value for key, value in headers.items() if key.lower() not in drop}


def _response_headers(response: requests.Response) -> tuple[tuple[str, str], ...]:
    """透传响应头，保留 Set-Cookie 多值，过滤逐跳头与编码/长度头。"""
    pairs: list[tuple[str, str]] = []
    raw = getattr(response, "raw", None)
    raw_headers = getattr(raw, "headers", None)
    if raw_headers is not None and hasattr(raw_headers, "getlist"):
        cookie_added = False
        for key, value in raw_headers.items():
            lowered = key.lower()
            if lowered in _RESPONSE_DROP:
                continue
            if lowered == "set-cookie":
                if cookie_added:
                    continue
                cookie_added = True
                for cookie in raw_headers.getlist("Set-Cookie"):
                    pairs.append(("Set-Cookie", cookie))
                continue
            pairs.append((key, value))
        return tuple(pairs)
    for key, value in response.headers.items():
        if key.lower() not in _RESPONSE_DROP:
            pairs.append((key, value))
    return tuple(pairs)


def call_upstream(
    rule: ForwardRule,
    method: str,
    path: str,
    query_string: bytes,
    headers: Mapping[str, str],
    body: bytes,
    request_id: str,
) -> UpstreamResult:
    """执行一次转发。纯逻辑，便于 mock 测试；不依赖 Flask 请求对象。"""
    base = config.target_base_url()
    if not _valid_base(base):
        logger.error("forward_target_invalid target=%s", base)
        return UpstreamResult(
            "error",
            request_id,
            status=502,
            body=_error_body("网关目标地址配置无效"),
            reason="invalid_target",
        )

    url = base + to_upstream_path(path)
    if query_string:
        url += "?" + query_string.decode("latin-1")

    outbound = _filter_headers(headers, _REQUEST_DROP)
    outbound["X-Request-Id"] = request_id

    started = time.perf_counter()
    try:
        response = SESSION.request(
            method.upper(),
            url,
            headers=outbound,
            data=body or None,
            timeout=(config.connect_timeout(), config.read_timeout()),
            allow_redirects=False,
        )
    except requests.exceptions.ConnectionError as exc:
        duration = round((time.perf_counter() - started) * 1000, 2)
        if config.fallback_on_connect_error():
            logger.warning(
                "forward_fallback reason=connect_error method=%s path=%s domain=%s "
                "duration_ms=%s request_id=%s detail=%s",
                method,
                path,
                rule.domain,
                duration,
                request_id,
                type(exc).__name__,
            )
            return UpstreamResult(
                "fallback", request_id, reason="connect_error", duration_ms=duration
            )
        logger.error(
            "forward_error reason=connect_error method=%s path=%s duration_ms=%s request_id=%s",
            method,
            path,
            duration,
            request_id,
        )
        return UpstreamResult(
            "error",
            request_id,
            status=502,
            body=_error_body("网关转发失败，请稍后重试"),
            reason="connect_error",
            duration_ms=duration,
        )
    except requests.exceptions.Timeout as exc:
        duration = round((time.perf_counter() - started) * 1000, 2)
        # 读超时不得回退：新服务可能已经落库，回退会造成双写。
        logger.error(
            "forward_error reason=read_timeout method=%s path=%s duration_ms=%s "
            "request_id=%s detail=%s",
            method,
            path,
            duration,
            request_id,
            type(exc).__name__,
        )
        return UpstreamResult(
            "error",
            request_id,
            status=504,
            body=_error_body("上游服务响应超时"),
            reason="read_timeout",
            duration_ms=duration,
        )
    except requests.exceptions.RequestException as exc:
        duration = round((time.perf_counter() - started) * 1000, 2)
        logger.error(
            "forward_error reason=request_exception method=%s path=%s duration_ms=%s "
            "request_id=%s detail=%s",
            method,
            path,
            duration,
            request_id,
            type(exc).__name__,
        )
        return UpstreamResult(
            "error",
            request_id,
            status=502,
            body=_error_body("网关转发失败，请稍后重试"),
            reason="request_exception",
            duration_ms=duration,
        )
    except Exception as exc:  # noqa: BLE001 - 未知异常也不得回退，避免状态不明时双写
        duration = round((time.perf_counter() - started) * 1000, 2)
        logger.exception(
            "forward_error reason=unknown method=%s path=%s duration_ms=%s request_id=%s",
            method,
            path,
            duration,
            request_id,
        )
        return UpstreamResult(
            "error",
            request_id,
            status=502,
            body=_error_body("网关转发失败，请稍后重试"),
            reason="unknown:" + type(exc).__name__,
            duration_ms=duration,
        )

    duration = round((time.perf_counter() - started) * 1000, 2)
    if response.status_code == 404 and config.fallback_on_404():
        logger.warning(
            "forward_fallback reason=upstream_404 method=%s path=%s domain=%s "
            "duration_ms=%s request_id=%s",
            method,
            path,
            rule.domain,
            duration,
            request_id,
        )
        return UpstreamResult(
            "fallback", request_id, reason="upstream_404", duration_ms=duration
        )

    logger.info(
        "forwarded method=%s path=%s domain=%s status=%s duration_ms=%s request_id=%s",
        method,
        path,
        rule.domain,
        response.status_code,
        duration,
        request_id,
    )
    return UpstreamResult(
        "forwarded",
        request_id,
        status=response.status_code,
        headers=_response_headers(response),
        body=response.content,
        duration_ms=duration,
    )


def maybe_forward() -> Response | None:
    """Flask before_request 钩子：命中白名单且开关打开时短路老视图。"""
    req = flask_request
    endpoint = req.endpoint or "-"
    rule = match_rule(req.method, req.path)

    # 静态资源 / SocketIO 通道不属于业务路由，避免它们淹没决策日志。
    if req.path.startswith("/static/") or req.path.startswith("/socket.io/"):
        return None

    # 所有非静态请求都在入口生成 request_id，确保"未命中白名单"日志也能串联。
    request_id = _request_id(req.headers.get("X-Request-Id", ""))
    flask_g.gyl_request_id = request_id

    # 未命中白名单：请求本来就不在迁移范围，继续走老实现。
    if rule is None:
        route_trace(
            "legacy_not_in_whitelist",
            method=req.method,
            path=req.path,
            endpoint=endpoint,
        )
        return None

    if not config.forwarding_enabled():
        route_trace(
            "legacy_master_off",
            method=req.method,
            path=req.path,
            endpoint=endpoint,
            domain=rule.domain,
            request_id=request_id,
        )
        return None
    if not config.domain_enabled(rule.domain):
        route_trace(
            "legacy_domain_off",
            method=req.method,
            path=req.path,
            endpoint=endpoint,
            domain=rule.domain,
            request_id=request_id,
        )
        return None

    upstream_path = to_upstream_path(req.path)
    route_trace(
        "forward",
        method=req.method,
        path=req.path,
        upstream=upstream_path,
        domain=rule.domain,
        endpoint_bypassed=endpoint,
        request_id=request_id,
    )
    # cache=True：即便随后回退，老视图仍可读取 get_data()/form/files。
    body = req.get_data(cache=True)
    result = call_upstream(
        rule,
        req.method,
        req.path,
        req.query_string,
        dict(req.headers),
        body,
        request_id,
    )
    if result.action == "fallback":
        route_trace(
            "fallback_to_legacy",
            method=req.method,
            path=req.path,
            endpoint=endpoint,
            domain=rule.domain,
            reason=result.reason,
            request_id=request_id,
        )
        return None
    if result.action == "error":
        route_trace(
            "gateway_error",
            method=req.method,
            path=req.path,
            domain=rule.domain,
            reason=result.reason,
            status=result.status,
            request_id=request_id,
        )

    headers = [(k, v) for k, v in result.headers if k.lower() != "x-request-id"]
    headers.append(("X-Request-Id", result.request_id))
    return Response(
        response=result.body,
        status=result.status or 502,
        headers=headers,
        # 网关自造的 502/504 响应体是 JSON，必须显式指定，前端才能 get_json()。
        content_type="application/json" if result.action == "error" else None,
    )


def install_forwarding(app: Any) -> None:
    """把转发钩子装到老 Flask app；重复调用无副作用。"""
    marker = "_gyl_forwarding_installed"
    if getattr(app, marker, False):
        return
    app.before_request(maybe_forward)
    setattr(app, marker, True)
