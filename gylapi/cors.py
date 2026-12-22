"""开发期跨域支持：让 OA 前端页面（localhost 开发）调用本机 gylapi 康复接口。

设计约束：
- 默认关闭。只有显式配置白名单来源才注册中间件，生产环境留空即零影响。
- 只放通来源、凭证、方法与常用请求头；不改动鉴权模型（康复接口仍按既有方式校验）。
- 用 starlette 标准 CORSMiddleware，预检(OPTIONS)由其直接应答。

配置（GYL_ 前缀，经 core.env_file 注入 os.environ）：
    GYL_CORS_ORIGINS          逗号分隔的来源白名单，如 http://localhost:6060,http://127.0.0.1:6060
    GYL_CORS_ALLOW_CREDENTIALS 是否允许携带凭证（默认 true）

注意：allow_origins 必须是明确的来源，不能用 "*"（带凭证时浏览器禁止通配符）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from starlette.middleware.cors import CORSMiddleware

_ALLOW_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
_ALLOW_HEADERS = (
    "Authorization",
    "Content-Type",
    "token",
    "X-Token",
    "X-Requested-With",
    "Accept",
    "Origin",
)


@dataclass(frozen=True)
class CorsConfig:
    origins: tuple[str, ...] = ()
    allow_credentials: bool = True

    @classmethod
    def from_env(cls) -> "CorsConfig":
        raw = os.getenv("GYL_CORS_ORIGINS", "")
        origins = tuple(item.strip().rstrip("/") for item in raw.split(",") if item.strip())
        cred = os.getenv("GYL_CORS_ALLOW_CREDENTIALS", "true").lower() in {
            "1",
            "true",
            "yes",
        }
        return cls(origins=origins, allow_credentials=cred)

    @property
    def enabled(self) -> bool:
        return bool(self.origins)


def install_cors(app, config: CorsConfig | None = None) -> CorsConfig:
    """按配置挂载 CORS 中间件；返回实际生效的配置（便于测试与启动日志）。"""
    cfg = config or CorsConfig.from_env()
    if cfg.enabled:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(cfg.origins),
            allow_credentials=cfg.allow_credentials,
            allow_methods=list(_ALLOW_METHODS),
            allow_headers=list(_ALLOW_HEADERS),
        )
    return cfg
