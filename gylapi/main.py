"""GYL 系统 FastAPI 入口（阶段 1 骨架）。

本入口承载可观测性基础设施与 config/db/redis 底座；业务域路由按域接入。
严格不导入 gevent、SocketIO、main.py 或 main_mz.py。
"""

from __future__ import annotations

import sys
from pathlib import Path

# 允许以脚本方式直接运行（PyCharm "Script path" / `python gylapi/main.py`）。
# 脚本模式下 __package__ 为空，相对导入会报 "no known parent package"；
# 这里把项目根加入 sys.path 并补齐 __package__，模块方式运行时不进入此分支。
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "gylapi"

from contextlib import asynccontextmanager  # noqa: E402

from fastapi import FastAPI  # noqa: E402

from . import __version__  # noqa: E402

from .api import include_domains  # noqa: E402
from .api.body import BodyCaptureMiddleware  # noqa: E402
from .api.legacy import install_legacy_error_handler  # noqa: E402
from .core.config import Settings, get_settings  # noqa: E402
from .core.exception import install_exception_handlers  # noqa: E402
from .core.logging import configure_logging, get_logger  # noqa: E402
from .cors import install_cors  # noqa: E402
from .health import ProbeResult, readiness_registry, router as health_router  # noqa: E402
from .middleware import RequestContextMiddleware  # noqa: E402
from .security import SecurityMiddleware  # noqa: E402

logger = get_logger("gylapi")

# 只有配置显式启用的依赖才注册探针；未启用即跳过，不误判 readiness 失败。
_DB_PROBE = "db"
_REDIS_PROBE = "redis"
_SCS_DEPS_PROBE = "shift_change_dependencies"


def _enable_infra(settings: Settings) -> None:
    """按配置建立连接池并注册就绪探针；单个依赖失败只影响自身探针。"""
    from .core.db import configure_database
    from .core.redis import configure_redis

    if settings.db_enabled:
        try:
            configure_database(settings)

            def db_probe() -> ProbeResult:
                # 运行时取当前全局对象，避免闭包捕获 lifespan 前的旧引用。
                from .core.db import db as current_db

                try:
                    current_db.ping()
                    return ProbeResult(_DB_PROBE, True)
                except Exception as exc:  # noqa: BLE001 - 探针需吞并转为结果
                    return ProbeResult(_DB_PROBE, False, type(exc).__name__)

            readiness_registry.register(_DB_PROBE, db_probe)
        except Exception as exc:  # noqa: BLE001 - 启动失败要留下日志而非静默
            logger.error("db_init_failed reason=%s", type(exc).__name__)
            readiness_registry.register(
                _DB_PROBE,
                lambda: ProbeResult(_DB_PROBE, False, "init_failed"),
            )

    if settings.redis_enabled:
        try:
            configure_redis(settings)

            def redis_probe() -> ProbeResult:
                # 运行时取当前全局对象，避免闭包捕获 lifespan 前的旧引用。
                from .core.redis import redis_client as current_redis

                try:
                    current_redis.ping()
                    return ProbeResult(_REDIS_PROBE, True)
                except Exception as exc:  # noqa: BLE001
                    return ProbeResult(_REDIS_PROBE, False, type(exc).__name__)

            readiness_registry.register(_REDIS_PROBE, redis_probe)
        except Exception as exc:  # noqa: BLE001
            logger.error("redis_init_failed reason=%s", type(exc).__name__)
            readiness_registry.register(
                _REDIS_PROBE,
                lambda: ProbeResult(_REDIS_PROBE, False, "init_failed"),
            )


def _gate_domain_dependencies(settings: Settings) -> None:
    """启动期依赖门禁：域开启但其依赖缺配置时注册失败探针。

    避免"路由已注册、readiness 却 ready、接口却全部失败"的误判。当前覆盖
    shift_change：它依赖 DB（读写）、Redis（锁/缓存）、HIS PG（患者/科室查询）。
    HIS 依赖通过 ``legacy_global_tools.call_new_his_pg`` 使用，必须启用且配好用户。
    """
    from .api.flags import domain_enabled

    if not domain_enabled("SHIFT_CHANGE"):
        return

    missing: list[str] = []
    if not settings.db_enabled or not settings.db_user:
        missing.append("db")
    if not settings.redis_enabled:
        missing.append("redis")
    if not settings.his_pg_enabled or not settings.his_pg_user:
        missing.append("his_pg")

    if not missing:
        readiness_registry.unregister(_SCS_DEPS_PROBE)
        return

    logger.error("shift_change_dependency_gate_failed missing=%s", ",".join(missing))

    def scs_deps_probe() -> ProbeResult:
        return ProbeResult(_SCS_DEPS_PROBE, False, "missing=" + ",".join(missing))

    readiness_registry.register(_SCS_DEPS_PROBE, scs_deps_probe)


def _disable_infra() -> None:
    """关闭连接池并注销探针，保证 lifespan 可重复启停。"""
    from .core.db import shutdown_database
    from .core.redis import shutdown_redis

    readiness_registry.unregister(_DB_PROBE)
    readiness_registry.unregister(_REDIS_PROBE)
    readiness_registry.unregister(_SCS_DEPS_PROBE)
    shutdown_database()
    shutdown_redis()


def create_app(settings: Settings | None = None) -> FastAPI:
    configure_logging()
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger.info("gylapi_lifespan_start version=%s env=%s", __version__, settings.env)
        _enable_infra(settings)
        _gate_domain_dependencies(settings)
        try:
            yield
        finally:
            _disable_infra()
            logger.info("gylapi_lifespan_stop version=%s", __version__)

    app = FastAPI(
        title="GYL API",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    # RequestContextMiddleware 后加入，因此位于最外层，先设置 request_id；
    # 安全中间件在内层拦截时也能拿到同一个 request_id。
    app.add_middleware(SecurityMiddleware)
    app.add_middleware(BodyCaptureMiddleware)
    app.add_middleware(RequestContextMiddleware)
    # CORS 最后加入 → 位于最外层，预检 OPTIONS 由 starlette CORSMiddleware 直接应答；
    # 默认白名单为空（不注册），仅本地开发配置 GYL_CORS_ORIGINS 后生效。
    cors_cfg = install_cors(app)
    if cors_cfg.enabled:
        logger.info("cors_enabled origins=%s credentials=%s", cors_cfg.origins, cors_cfg.allow_credentials)
    app.include_router(health_router)
    include_domains(app)
    install_exception_handlers(app)
    install_legacy_error_handler(app)
    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    # 直接传 app 对象，避免 uvicorn 默认 dictConfig 覆盖本服务的 JSON 日志配置。
    # 生产多 worker 用 gunicorn，日志配置在 gunicorn 侧同样需关闭默认 logging 配置。
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8083, # 线上改为 6099
        log_config=None,
        access_log=False,
    )
