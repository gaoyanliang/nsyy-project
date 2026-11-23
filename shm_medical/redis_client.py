"""Redis 客户端单例：用于会话、验证码、去重缓存、任务状态。"""
import logging
from typing import Optional

import redis

from .config import settings

logger = logging.getLogger(__name__)

_client: Optional[redis.Redis] = None


def get_redis() -> Optional[redis.Redis]:
    global _client
    if _client is None:
        try:
            _client = redis.Redis(
                host=settings.REDIS_HOST,
                port=settings.REDIS_PORT,
                db=settings.REDIS_DB,
                password=settings.REDIS_PASSWORD or None,
                decode_responses=True,
                socket_connect_timeout=5,
                health_check_interval=30,
            )
            _client.ping()
            logger.info("Redis 连接成功")
        except Exception as e:
            logger.warning(f"Redis 连接失败，将降级运行：{e}")
            _client = None
    return _client


def k(name: str) -> str:
    """统一 key 前缀，避免多项目冲突。"""
    return f"{settings.REDIS_PREFIX}{name}"


def setex(name: str, seconds: int, value: str) -> bool:
    r = get_redis()
    if not r:
        return False
    return r.setex(k(name), seconds, value)


def get(name: str) -> Optional[str]:
    r = get_redis()
    if not r:
        return None
    return r.get(k(name))


def delete(name: str) -> bool:
    r = get_redis()
    if not r:
        return False
    return bool(r.delete(k(name)))


def exists(name: str) -> bool:
    r = get_redis()
    if not r:
        return False
    return bool(r.exists(k(name)))
