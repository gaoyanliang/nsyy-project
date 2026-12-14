"""签名原文缓存：替代老服务的 flask_cache（进程内 simple cache）。

老实现把 ``sign_{bizSn}`` 放在进程内存，4 worker 下推送签名落在 worker A、
回调验签落到 worker B 时会取不到原文。这里统一走 Redis，带 TTL 自动过期。
"""

from __future__ import annotations

import json
from typing import Any

from ...core.logging import get_logger
from ...core.redis import RedisUnavailable, redis_client

logger = get_logger("gylapi.signing.store")

_KEY_PREFIX = "gyl:signing:sign_org:"
_TTL_SECONDS = 3600  # 对齐老实现 flask_cache timeout=3600


def _key(biz_sn: str) -> str:
    return _KEY_PREFIX + biz_sn


def put_sign_org(biz_sn: str, context: dict[str, Any]) -> None:
    """缓存签名原文；Redis 不可用时明确抛错，不静默降级到进程内缓存。"""
    if not biz_sn:
        raise ValueError("bizSn 不能为空")
    try:
        raw = redis_client.raw
        raw.set(_key(biz_sn), json.dumps(context, ensure_ascii=False), ex=_TTL_SECONDS)
    except RedisUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("signing_cache_put_failed: %s", type(exc).__name__)
        raise RuntimeError("签名原文缓存写入失败") from exc


def get_sign_org(biz_sn: str) -> dict[str, Any] | None:
    """读取签名原文；不存在或过期返回 None。"""
    try:
        raw = redis_client.raw
        value = raw.get(_key(biz_sn))
    except RedisUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("signing_cache_get_failed: %s", type(exc).__name__)
        raise RuntimeError("签名原文缓存读取失败") from exc
    if value is None:
        return None
    try:
        decoded = json.loads(value)
    except (ValueError, TypeError) as exc:
        logger.error("signing_cache_bad_json: %s", type(exc).__name__)
        return None
    return decoded if isinstance(decoded, dict) else None
