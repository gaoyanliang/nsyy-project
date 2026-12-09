"""GYL Redis 底座：连接池 + 超时 + 健康检查 + 就绪探针。

设计原则：
- 只服务 gylapi，不复用旧系统的 redis 连接，也不 import 任何业务模块。
- 未启用时拒绝执行并给出明确异常，不静默降级、不连到默认库。
- 提供同步接口；async 调用方用 ``asyncio.to_thread`` 包裹。
- 日志与异常只记录异常类名，不记录口令或键值内容。
- 环境变量见 :mod:`gylapi.core.config`。
"""

from __future__ import annotations

import uuid
from typing import Any

from .config import Settings, get_settings
from .logging import get_logger

logger = get_logger("gylapi.redis")

# 分布式锁：仅当 value 与持有 token 一致时才删除，避免 A 的过期任务删掉 B 的锁。
_UNLOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""


class RedisUnavailable(RuntimeError):
    """Redis 未配置、连接池不可用或连接失败。"""


def _safe_reason(exc: BaseException) -> str:
    return type(exc).__name__


class RedisClient:
    """基于 redis-py 连接池的同步 Redis 访问对象。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: Any = None

    def configure(self, settings: Settings | None = None) -> None:
        """按配置建立连接池。``settings`` 非空时**原地替换**本实例配置。

        全局 ``redis_client`` 在 import 时就被 DR redis_store 等模块绑定，
        不能在 lifespan 里整体替换对象，否则引用方持有未配置的旧实例。
        """
        if settings is not None:
            self._settings = settings
        if self._client is not None:
            self.close()  # 重复配置先关闭旧池，避免连接泄漏
        if not self._settings.redis_enabled:
            raise RedisUnavailable("Redis is disabled (GYL_REDIS_ENABLED=false)")
        try:
            import redis
        except ImportError as exc:  # pragma: no cover - 生产锁已包含
            raise RedisUnavailable(f"redis driver missing: {_safe_reason(exc)}") from exc

        self._client = redis.Redis(**self._settings.redis_connect_kwargs())
        logger.info(
            "redis_pool_ready host=%s port=%s db=%s maxconn=%s",
            self._settings.redis_host,
            self._settings.redis_port,
            self._settings.redis_db,
            self._settings.redis_max_connections,
        )

    def close(self) -> None:
        """关闭连接池；未初始化时静默返回（幂等关闭）。"""
        client = self._client
        self._client = None
        if client is None:
            return
        try:
            client.close()
        except Exception as exc:  # pragma: no cover
            logger.warning("redis_close_failed reason=%s", _safe_reason(exc))
        logger.info("redis_pool_closed")

    @property
    def configured(self) -> bool:
        return self._client is not None

    @property
    def raw(self) -> Any:
        """返回底层 redis.Redis 供 service 层使用（连接未就绪时抛错）。"""
        if self._client is None:
            raise RedisUnavailable("Redis pool not configured; call configure() first")
        return self._client

    def ping(self) -> None:
        """就绪探针：PING 失败抛 RedisUnavailable（消息脱敏）。"""
        try:
            self.raw.ping()
        except Exception as exc:
            logger.warning("redis_ping_failed reason=%s", _safe_reason(exc))
            raise RedisUnavailable(f"ping failed: {_safe_reason(exc)}") from exc


redis_client = RedisClient(get_settings())


def configure_redis(settings: Settings | None = None) -> RedisClient:
    """按配置初始化全局 Redis 连接池。

    **原地配置，绝不替换** ``redis_client`` 对象：DR redis_store 在 import 时
    就绑定了它的引用，整体替换会让 DR 的锁/缓存持有未配置的旧实例。
    """
    if settings is not None and redis_client.configured and redis_client._settings is settings:
        return redis_client
    redis_client.configure(settings)
    return redis_client


def shutdown_redis() -> None:
    """关闭全局 Redis 连接池（幂等）。"""
    redis_client.close()


def new_lock_token() -> str:
    """生成一次性锁 token（uuid4），用于校验锁的持有者。"""
    return uuid.uuid4().hex


def acquire_lock(
    client: Any,
    key: str,
    token: str,
    ttl_seconds: int,
) -> bool:
    """SET key token EX ttl NX；抢到返回 True。"""
    return bool(client.set(key, token, ex=ttl_seconds, nx=True))


def release_lock(client: Any, key: str, token: str) -> bool:
    """Lua 校验 token 后原子释放锁。

    返回是否由本 token 持有者删除；token 不匹配（锁已被他人接管/已过期）时
    返回 False，绝不误删别人的锁。Redis 异常时记录日志并保守返回 False，
    不向调用方抛出（释放失败由锁 TTL 兜底）。
    """
    try:
        result = client.eval(_UNLOCK_LUA, 1, key, token)
        return bool(result)
    except Exception as exc:  # noqa: BLE001 - 释放失败不能影响主流程，TTL 兜底
        logger.warning("redis_unlock_failed key=%s reason=%s", key, _safe_reason(exc))
        return False


class _LegacyRedisAdapter:
    """redis-py 模块代理（兼容入口）。

    让 ``redis.ConnectionPool(...)`` 与 ``redis.Redis(...)`` 保持旧写法，
    同时把连接参数统一注入 ``GYL_*`` 配置，并强制 ``protocol=2``（RESP2）。
    redis-py 8.x 支持 protocol 参数且默认改为 RESP3（连接发 ``HELLO 3``），
    但服务端 Redis < 6.0 不支持该命令，故此处显式锁 RESP2。
    """

    @staticmethod
    def ConnectionPool(**kwargs: Any):  # noqa: N802 - 对齐 redis-py API
        """构造连接池对象（惰性，不立即建网络连），统一注入超时配置。

        不在 import 期校验 GYL_REDIS_ENABLED：server.py/task.py 在模块顶层建池，
        严格校验会让路由注册整体失败；门禁放在 :meth:`Redis` 首次取客户端时。
        """
        import redis as redis_lib

        settings = get_settings()
        kwargs.update(
            host=settings.redis_host,
            port=settings.redis_port,
            db=settings.redis_db,
            decode_responses=True,
            socket_timeout=settings.redis_socket_timeout,
            socket_connect_timeout=settings.redis_connect_timeout,
            max_connections=settings.redis_max_connections,
        )
        password = settings.redis_password.get_secret_value()
        if password:
            kwargs["password"] = password
        # 强制 RESP2：redis-py 8.x 默认 RESP3 会发 HELLO 3，旧版 Redis 不支持。
        # 调用方即便传入 protocol 也以 2 为准，保证两条连接入口行为一致。
        kwargs["protocol"] = 2
        return redis_lib.ConnectionPool(**kwargs)

    @staticmethod
    def Redis(**kwargs: Any):  # noqa: N802 - 对齐 redis-py API
        """取客户端；Redis 未启用时明确抛错，不允许旁路直连默认库。"""
        import redis as redis_lib

        settings = get_settings()
        if not settings.redis_enabled:
            raise RedisUnavailable("Redis is disabled (GYL_REDIS_ENABLED=false)")
        return redis_lib.Redis(**kwargs)


legacy_redis = _LegacyRedisAdapter()
