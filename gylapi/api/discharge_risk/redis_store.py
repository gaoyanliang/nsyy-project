"""discharge_risk 域 Redis 锁与缓存（FastAPI 版）。

对应旧 ``gylmodules/discharge_risk/redis_client.py``：
acquire_lock / release_lock / clear_stat_cache。底层复用 gylapi redis 底座，
未启用或未配置时显式报错，不静默连库。

安全锁：acquire 时写入唯一 token，release 时用 Lua 校验 token 一致才删，
避免锁超时后误删他人持有的锁。token 参数可选——不传时退化为旧语义
（无条件删除），仅供仍需兼容旧行为的调用方；router 内始终传 token。
灰度期新旧进程共享 ``lock:import``：新服务持有期间值是 token、老服务 release
时无条件删属其自身逻辑；老服务持有期间值是 "1"，新服务带 token release 时
Lua 校验不通过不会误删，因此双向安全。
"""

from __future__ import annotations

import uuid
from typing import Any

from ...core.redis import redis_client

# 仅当 KEYS[1] 的值等于 ARGV[1]（本进程 token）才删除，避免误删他人锁。
_UNLOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""


def _raw() -> Any:
    return redis_client.raw  # 未配置时抛 RedisUnavailable


def new_token() -> str:
    """生成一次锁持有期的唯一 token。"""
    return uuid.uuid4().hex


def acquire_lock(key: str, expire: int = 600, token: str | None = None) -> bool:
    value = token if token is not None else "1"  # 不传 token 保持旧语义
    return bool(_raw().set(key, value, nx=True, ex=expire))


def release_lock(key: str, token: str | None = None) -> None:
    client = _raw()
    if token is None:
        client.delete(key)  # 旧语义，兼容未改造的调用方
        return
    client.eval(_UNLOCK_LUA, 1, key, token)


def clear_stat_cache() -> None:
    client = _raw()
    for key in client.scan_iter("stat:daily:*"):
        client.delete(key)


def cache_get(key: str) -> str | None:
    return _raw().get(key)


def cache_set(key: str, value: str, ex: int = 60) -> None:
    _raw().set(key, value, ex=ex)
