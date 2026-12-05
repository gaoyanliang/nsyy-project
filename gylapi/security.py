"""GYL 应用层安全补偿控制。

背景：鉴权暂不改造，灰度期由外部网关/运维负责新旧分流，本中间件只保护 gylapi 自身。

两道控制：
1. 来源 CIDR 白名单 —— 默认不启用（外部网关可能已做来源过滤）；显式配置后生效。
2. 敏感路径关键字拦截 —— 任意 SQL、开放代理、重置密码、文件上传等接口迁入前先挡住。

注意：中间件只保护新服务；旧 Flask 上的同类接口要等阶段 4 迁入 gylapi 后才受控。
"""

from __future__ import annotations

import ipaddress
import json
import os
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, MutableMapping

from .core.context import get_request_id
from .core.exception import ErrorCode, build_error_payload
from .core.logging import get_logger

logger = get_logger("gylapi.security")

DEFAULT_BLOCKED_KEYWORDS = (
    "execute_sql",
    "sql_exec",
    "run_sql",
    "proxy",
    "reset_password",
    "reset_mail",
    "upload",
)

_Scope = MutableMapping[str, Any]
_Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
_Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]


@dataclass(frozen=True)
class SecurityConfig:
    enabled: bool = True
    allowed_cidrs: tuple[ipaddress._BaseNetwork, ...] = ()
    blocked_path_keywords: tuple[str, ...] = DEFAULT_BLOCKED_KEYWORDS

    @classmethod
    def from_env(cls) -> "SecurityConfig":
        enabled = os.getenv("GYL_SECURITY_ENABLED", "true").lower() in {
            "1",
            "true",
            "yes",
        }
        cidrs: list[ipaddress._BaseNetwork] = []
        for item in os.getenv("GYL_ALLOWED_CIDRS", "").split(","):
            item = item.strip()
            if not item:
                continue
            try:
                cidrs.append(ipaddress.ip_network(item, strict=False))
            except ValueError:
                logger.warning("invalid_cidr ignored value=%s", item)
        raw_keywords = os.getenv("GYL_BLOCKED_PATH_KEYWORDS")
        if raw_keywords is None:
            keywords = DEFAULT_BLOCKED_KEYWORDS
        else:
            keywords = tuple(
                item.strip().lower() for item in raw_keywords.split(",") if item.strip()
            )
        return cls(
            enabled=enabled,
            allowed_cidrs=tuple(cidrs),
            blocked_path_keywords=keywords,
        )


class SecurityMiddleware:
    """来源白名单与敏感路径拦截，拒绝响应复用统一错误结构。"""

    def __init__(
        self,
        app: Callable[..., Awaitable[None]],
        config: SecurityConfig | None = None,
    ) -> None:
        self.app = app
        self.config = config or SecurityConfig.from_env()

    async def __call__(self, scope: _Scope, receive: _Receive, send: _Send) -> None:
        if scope["type"] != "http" or not self.config.enabled:
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        client = scope.get("client")
        client_ip = client[0] if client else ""
        reason = self._check(client_ip, path)

        if reason:
            logger.warning(
                "security_blocked reason=%s path=%s client_ip=%s",
                reason,
                path,
                client_ip,
                extra={
                    "event": "security_block",
                    "reason": reason,
                    "path": path,
                    "client_ip": client_ip,
                },
            )
            await self._deny(send)
            return

        await self.app(scope, receive, send)

    def _check(self, client_ip: str, path: str) -> str:
        if self.config.allowed_cidrs:
            try:
                address = ipaddress.ip_address(client_ip)
            except ValueError:
                return "invalid_client_ip"
            if not any(address in network for network in self.config.allowed_cidrs):
                return "ip_not_allowed"

        lowered = path.lower()
        for keyword in self.config.blocked_path_keywords:
            if keyword and keyword in lowered:
                return "sensitive_path"
        return ""

    async def _deny(self, send: _Send) -> None:
        body = json.dumps(
            build_error_payload(ErrorCode.FORBIDDEN, "访问被拒绝"),
            ensure_ascii=False,
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"x-request-id", get_request_id().encode("latin-1")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})
