"""交接班刷新任务后台队列：投递/状态/worker 消费契约。"""

from __future__ import annotations

import json
from collections import deque

import pytest

from gylapi.api.shift_change import refresh_queue as rq
from gylapi.core.config import get_settings


class _FakeRedis:
    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.queue: deque[str] = deque()
        self.ttl: dict[str, int] = {}
        self.locks: dict[str, str] = {}

    def pipeline(self):
        outer = self

        class _Pipe:
            def __init__(self) -> None:
                self.ops = []

            def hset(self, key, mapping=None, **kwargs):
                self.ops.append(("hset", key, dict(mapping or {})))
                return self

            def expire(self, key, ttl):
                self.ops.append(("expire", key, ttl))
                return self

            def rpush(self, key, value):
                self.ops.append(("rpush", key, value))
                return self

            def execute(self):
                for op in self.ops:
                    if op[0] == "hset":
                        outer.hashes.setdefault(op[1], {}).update(op[2])
                    elif op[0] == "expire":
                        outer.ttl[op[1]] = op[2]
                    elif op[0] == "rpush":
                        outer.queue.append(op[2])
                return []

        return _Pipe()

    def hset(self, key, mapping=None, **kwargs):
        self.hashes.setdefault(key, {}).update(mapping or {})

    def expire(self, key, ttl):
        self.ttl[key] = ttl

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    def rpush(self, key, value):
        self.queue.append(value)

    def blpop(self, key, timeout=2):
        if not self.queue:
            return None
        return (key, self.queue.popleft())

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.locks:
            return False
        self.locks[key] = str(value)
        return True

    def eval(self, script, numkeys, key, token):
        # 对应 core.redis._UNLOCK_LUA：token 一致才删除。
        if self.locks.get(key) == token:
            del self.locks[key]
            return 1
        return 0


@pytest.fixture
def fake_redis(monkeypatch) -> _FakeRedis:
    settings = get_settings().model_copy(update={
        "redis_enabled": True,
        "scs_refresh_async": True,
    })
    fake = _FakeRedis()
    monkeypatch.setattr(rq, "get_settings", lambda: settings)
    monkeypatch.setattr(rq.redis_client, "_client", fake)
    monkeypatch.setattr(rq.redis_client, "_settings", settings)
    return fake


def test_enqueue_returns_task_id_and_stores_status(fake_redis: _FakeRedis) -> None:
    task_id = rq.enqueue_refresh({"dept_id": "123"})
    assert task_id
    assert list(fake_redis.queue) == [task_id]
    key = rq._task_key(task_id)
    assert fake_redis.hashes[key]["status"] == rq.STATUS_QUEUED
    assert json.loads(fake_redis.hashes[key]["payload"]) == {"dept_id": "123"}
    assert fake_redis.ttl[key] > 0


def test_get_task_status_returns_none_for_unknown(fake_redis: _FakeRedis) -> None:
    assert rq.get_task_status("missing") is None


def test_get_task_status_reflects_stored_fields(fake_redis: _FakeRedis) -> None:
    task_id = rq.enqueue_refresh({"dept_id": "1"})
    status = rq.get_task_status(task_id)
    assert status["task_id"] == task_id
    assert status["status"] == rq.STATUS_QUEUED
    assert status["result"] == "" and status["error"] == ""


def test_drain_once_marks_success_and_failure(fake_redis: _FakeRedis, monkeypatch) -> None:
    from gylapi.api.shift_change import task as scs_task

    ok_id = rq.enqueue_refresh({"dept_id": "ok"})
    bad_id = rq.enqueue_refresh({"dept_id": "bad"})

    def _run(payload, *, cooldown_lock=None):
        if payload.get("dept_id") == "bad":
            raise RuntimeError("患者 张三 信息")  # 患者信息不得进入状态

    monkeypatch.setattr(scs_task, "single_run_shift_change", _run)
    processed = rq.drain_once(max_tasks=5)
    assert processed == 2
    assert fake_redis.hashes[rq._task_key(ok_id)]["status"] == rq.STATUS_SUCCESS
    failed = fake_redis.hashes[rq._task_key(bad_id)]
    assert failed["status"] == rq.STATUS_FAILED
    assert "张三" not in failed.get("error", "")


def _cooldown_payload(**overrides):
    payload = {
        "dept_id": 100,
        "shift_type": 1,
        "shift_date": "2026-12-04",
        "shift_classes": 1,
        "time_slot": "08:00-16:00",
    }
    payload.update(overrides)
    return payload


def test_enqueue_rejects_repeated_click_during_cooldown(fake_redis: _FakeRedis) -> None:
    """异步模式连点：第二次入队在 HTTP 阶段就被拒，队列里只有一项。"""
    payload = _cooldown_payload()
    task_id = rq.enqueue_refresh(payload)

    with pytest.raises(rq.RefreshCooldownError, match="请先歇一歇"):
        rq.enqueue_refresh(payload)

    assert list(fake_redis.queue) == [task_id]
    # 锁信息随任务入队，供 worker 复用，不再二次抢锁。
    data = fake_redis.hashes[rq._task_key(task_id)]
    assert data["cooldown_key"].startswith("shift_change:refresh:")
    for part in ("100", "2026-12-04", "1-1"):  # 科室/日期/类型-班次类别进 key
        assert part in data["cooldown_key"]
    assert "08:00-16:00" not in data["cooldown_key"], "time_slot 不进 key"
    assert data["cooldown_token"]


def test_enqueue_allows_different_shift_during_cooldown(fake_redis: _FakeRedis) -> None:
    """type-classes 组合不同的班次不共享冷却锁；仅 time_slot 不同则共享。"""
    rq.enqueue_refresh(_cooldown_payload())
    rq.enqueue_refresh(_cooldown_payload(shift_classes=2))
    assert len(fake_redis.queue) == 2

    # 仅 time_slot 变化属同一班次，第二次入队应被冷却拒绝。
    with pytest.raises(rq.RefreshCooldownError):
        rq.enqueue_refresh(_cooldown_payload(time_slot="08:00-16:30"))


def test_enqueue_releases_lock_when_redis_write_fails(
    fake_redis: _FakeRedis, monkeypatch
) -> None:
    """入队写失败不能让用户白等一个 TTL，锁应立即释放。"""
    calls = []

    def _broken_pipeline():
        class _Broken:
            def hset(self, *a, **k):
                return self

            def expire(self, *a, **k):
                return self

            def rpush(self, *a, **k):
                return self

            def execute(self):
                raise RuntimeError("redis down")

        return _Broken()

    monkeypatch.setattr(fake_redis, "pipeline", _broken_pipeline)
    monkeypatch.setattr(rq, "release_lock", lambda c, k, t: calls.append((k, t)) or True)

    with pytest.raises(RuntimeError, match="redis down"):
        rq.enqueue_refresh(_cooldown_payload())

    assert len(calls) == 1, "入队失败应释放刚抢到的冷却锁"
    assert calls[0][0].startswith("shift_change:refresh:")


def test_drain_once_keeps_cooldown_on_success(fake_redis: _FakeRedis, monkeypatch) -> None:
    """worker 成功时复用入队锁且不释放，冷却延续到 TTL。"""
    from gylapi.api.shift_change import task as scs_task

    task_id = rq.enqueue_refresh(_cooldown_payload())
    data = fake_redis.hashes[rq._task_key(task_id)]
    expected = (data["cooldown_key"], data["cooldown_token"])
    seen = {}

    def _ok(payload, *, cooldown_lock=None):
        seen["lock"] = cooldown_lock

    monkeypatch.setattr(scs_task, "single_run_shift_change", _ok)
    assert rq.drain_once(max_tasks=1) == 1

    assert seen["lock"] == expected, "worker 必须复用 HTTP 入队时抢到的锁"
    assert expected[0] in fake_redis.locks, "成功不应释放锁，保留到 TTL 形成冷却"
    with pytest.raises(rq.RefreshCooldownError):
        rq.enqueue_refresh(_cooldown_payload())


def test_drain_once_releases_cooldown_on_failure(
    fake_redis: _FakeRedis, monkeypatch
) -> None:
    """worker 失败时释放锁，允许用户修正后立即重试。"""
    from gylapi.api.shift_change import task as scs_task

    task_id = rq.enqueue_refresh(_cooldown_payload())
    data = fake_redis.hashes[rq._task_key(task_id)]
    key = data["cooldown_key"]

    def _boom(payload, *, cooldown_lock=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(scs_task, "single_run_shift_change", _boom)
    assert rq.drain_once(max_tasks=1) == 1

    assert key not in fake_redis.locks, "失败应立即释放冷却锁"
    # 释放后用户修正数据，应能立即再次入队。
    rq.enqueue_refresh(_cooldown_payload())
