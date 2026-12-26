"""交接班刷新长任务的后台队列（可选，默认关闭）。

解决 ``/refresh_shift_data`` 同步执行长任务撞 gunicorn ``timeout=60`` 的问题：

- HTTP 路由（``scs_refresh_async=true`` 时）只把任务体投递到 Redis 队列，
  立即返回 ``task_id``，不再占着 HTTP worker。
- 独立 worker 进程（cron 每 30s 触发 ``python -m ...refresh_queue``）从队列
  取任务，调用 ``task.single_run_shift_change``，把状态/结果写回 Redis。
- 前端用 ``/scs/refresh_shift_data_status?task_id=...`` 轮询结果。

设计约束：
- 默认 ``scs_refresh_async=false``：路由仍走旧同步语义，契约不变。
- 队列与状态都带 TTL，避免任务堆积/僵尸记录。
- worker 用随机 token + Lua 抢锁，多个 worker 实例不会并发消费同一任务。
- Redis 未启用时投递直接抛错（由 P0-5 门禁保证开启本域时 Redis 必配）。
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any

from ...core.config import get_settings
from ...core.logging import get_logger
from ...core.metrics import get_counter, get_histogram, safe_inc, safe_observe
from ...core.redis import (
    RedisUnavailable,
    acquire_lock,
    new_lock_token,
    redis_client,
    release_lock,
)
from ..legacy import BusinessError

logger = get_logger("gylapi.scs.refresh_queue")


class RefreshCooldownError(BusinessError):
    """入队时冷却未过，拒绝继续投递（前端拿到 code=50000 + 提示文案）。

    继承 BusinessError：属用户可预期的限流，服务端不记 ERROR/WARNING。
    """


STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_SUCCESS = "success"
STATUS_FAILED = "failed"

# 队列项 / 状态键都只存引用与 payload，不存患者明文结果（避免隐私入 Redis）。
_TASK_KEY_PREFIX = "scs:refresh:task:"

# 业务指标直接走通用层声明，不再保留本域 metrics.py 包装模块。
REFRESH_TOTAL = get_counter(
    "gyl_scs_refresh_total",
    "交接班刷新任务结果（queued/success/failed）",
    ["status"],
    display_name="交接班刷新次数",
    description="按 queued、success、failed 统计的刷新任务投递与执行结果",
    unit="次",
    module="scs",
)
REFRESH_DURATION = get_histogram(
    "gyl_scs_refresh_duration_seconds",
    "交接班刷新任务执行耗时（秒）",
    display_name="交接班刷新耗时",
    description="异步刷新任务从开始执行到结束的耗时分布",
    unit="秒",
    module="scs",
)


def _client() -> Any:
    """返回已配置的 Redis 客户端；未启用时明确抛错。"""
    settings = get_settings()
    if not settings.redis_enabled or not redis_client.configured:
        raise RedisUnavailable("Redis is disabled or not configured")
    return redis_client.raw


def _task_key(task_id: str) -> str:
    return f"{_TASK_KEY_PREFIX}{task_id}"


def enqueue_refresh(payload: dict[str, Any]) -> str:
    """投递一个刷新任务，返回 task_id。HTTP 路由应立即返回该 id。

    冷却锁必须在 HTTP 请求线程里抢占：若等到 worker 执行时才检查，用户连续
    点击会在 worker 启动前全部成功入队，前端看到每次都"提交成功"，限流失效。
    抢到的锁随任务记录透传给 worker，成功保留到 TTL / 失败由 worker 释放。
    """
    settings = get_settings()
    client = _client()

    from . import task as scs_task

    cooldown_key = ""
    cooldown_token = ""
    if not scs_task.refresh_cooldown_bypassed(payload):
        cooldown_key = scs_task.refresh_cooldown_key(payload)
        cooldown_token = new_lock_token()
        if not acquire_lock(
            client, cooldown_key, cooldown_token, settings.scs_refresh_cooldown_seconds
        ):
            minutes = settings.scs_refresh_cooldown_seconds // 60
            raise RefreshCooldownError(
                f"请先歇一歇，给系统一点反应时间（{minutes}分钟刷一次）"
            )

    task_id = new_lock_token()
    record = {
        "task_id": task_id,
        "status": STATUS_QUEUED,
        "payload": payload,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        pipe = client.pipeline()
        pipe.hset(_task_key(task_id), mapping={
            "status": STATUS_QUEUED,
            "payload": json.dumps(payload, ensure_ascii=False),
            "created_at": record["created_at"],
            "result": "",
            "error": "",
            # worker 复用同一把锁；同步路径仍由 single_run_shift_change 自己抢。
            "cooldown_key": cooldown_key,
            "cooldown_token": cooldown_token,
        })
        pipe.expire(_task_key(task_id), settings.scs_refresh_task_ttl)
        pipe.rpush(settings.scs_refresh_queue, task_id)
        pipe.execute()
    except Exception:
        # 入队失败不能让用户白等一个 TTL；Lua 校验 token，不会误删他人锁。
        if cooldown_key:
            release_lock(client, cooldown_key, cooldown_token)
        raise
    # 入队成功不打日志：task_id 已回给前端，worker 的 success/failed 才是关键节点。
    safe_inc(REFRESH_TOTAL, labels=("queued",))
    return task_id


def get_task_status(task_id: str) -> dict[str, Any] | None:
    """查询任务状态；不存在/已过期返回 None。不返回患者明文。"""
    raw = _client().hgetall(_task_key(task_id))
    if not raw:
        return None
    data = {k: v for k, v in raw.items()}
    return {
        "task_id": task_id,
        "status": data.get("status", STATUS_QUEUED),
        "created_at": data.get("created_at", ""),
        "finished_at": data.get("finished_at", ""),
        # 结果只回是否成功与摘要，避免患者信息经 Redis 回显到前端。
        "result": data.get("result", ""),
        "error": data.get("error", ""),
    }


def _update_status(task_id: str, status: str, *, result: str = "", error: str = "") -> None:
    settings = get_settings()
    client = _client()
    key = _task_key(task_id)
    mapping: dict[str, str] = {"status": status}
    if result:
        mapping["result"] = result[:200]
    if error:
        mapping["error"] = error[:200]
    if status in (STATUS_SUCCESS, STATUS_FAILED):
        mapping["finished_at"] = datetime.now().isoformat(timespec="seconds")
    pipe = client.pipeline()
    pipe.hset(key, mapping=mapping)
    pipe.expire(key, settings.scs_refresh_task_ttl)
    pipe.execute()


def drain_once(max_tasks: int = 5) -> int:
    """消费队列里最多 ``max_tasks`` 个任务，返回实际处理数。

    抢 worker 锁避免多实例并发；每个任务从队列 BLPOP 后标记为 running，
    成功/失败都写回状态并释放锁。任务体异常被吞（写入 failed 状态），
    保证 worker 不因单个坏任务退出。
    """
    settings = get_settings()
    client = _client()
    lock_token = new_lock_token()
    if not acquire_lock(client, settings.scs_refresh_worker_lock, lock_token, 120):
        logger.info("refresh_worker_skip reason=another_worker_active")
        return 0

    processed = 0
    try:
        for _ in range(max_tasks):
            popped = client.blpop(settings.scs_refresh_queue, timeout=2)
            if not popped:
                break
            task_id = popped[1]
            raw = client.hgetall(_task_key(task_id))
            payload = json.loads(raw.get("payload", "{}")) if raw else {}
            _update_status(task_id, STATUS_RUNNING)
            # HTTP 入队时已抢到冷却锁的任务直接复用，避免 worker 二次抢锁失败。
            cooldown_key = (raw or {}).get("cooldown_key", "")
            cooldown_token = (raw or {}).get("cooldown_token", "")
            cooldown_lock = (
                (cooldown_key, cooldown_token) if cooldown_key and cooldown_token else None
            )
            try:
                from . import task as scs_task

                started = time.perf_counter()
                scs_task.single_run_shift_change(payload, cooldown_lock=cooldown_lock)
                safe_observe(REFRESH_DURATION, time.perf_counter() - started)
                safe_inc(REFRESH_TOTAL, labels=("success",))
                _update_status(task_id, STATUS_SUCCESS, result="ok")
                logger.info("refresh_task_success task_id=%s", task_id)
            except Exception as exc:  # noqa: BLE001 - 单个任务失败不影响 worker
                # 失败立即释放冷却锁，允许修正后重试（与同步路径一致）；
                # 成功不动锁，保留到 TTL 形成冷却。
                if cooldown_lock:
                    release_lock(client, cooldown_key, cooldown_token)
                # 只记异常类名，避免患者姓名/住院号进入日志与状态。
                reason = type(exc).__name__
                safe_inc(REFRESH_TOTAL, labels=("failed",))
                _update_status(task_id, STATUS_FAILED, error=reason)
                logger.error("refresh_task_failed task_id=%s reason=%s", task_id, reason)
            processed += 1
    finally:
        release_lock(client, settings.scs_refresh_worker_lock, lock_token)
    return processed


if __name__ == "__main__":
    # cron 以 `python -m gylapi.api.shift_change.refresh_queue` 直跑时手动收口。
    import sys

    from ...core.db import configure_database, shutdown_database
    from ...core.logging import configure_logging

    configure_logging()
    configure_database()
    code = 0
    try:
        n = drain_once(max_tasks=10)
        logger.info("refresh_worker_done processed=%s", n)
    except Exception as exc:  # noqa: BLE001
        logger.error("refresh_worker_failed reason=%s", type(exc).__name__)
        code = 1
    finally:
        shutdown_database()
    sys.exit(code)
