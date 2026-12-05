"""分布式锁：随机 token + Lua 原子释放，避免误删他人锁。"""

from __future__ import annotations

from unittest.mock import MagicMock

from gylapi.core.redis import acquire_lock, new_lock_token, release_lock, _UNLOCK_LUA


def test_new_lock_token_is_unique() -> None:
    assert new_lock_token() != new_lock_token()
    assert len(new_lock_token()) >= 32


def test_acquire_lock_uses_nx_ex() -> None:
    client = MagicMock()
    client.set.return_value = True
    assert acquire_lock(client, "k", "tok", 300) is True
    client.set.assert_called_once_with("k", "tok", ex=300, nx=True)
    client.set.return_value = False
    assert acquire_lock(client, "k", "tok", 300) is False


def test_release_lock_uses_lua_and_returns_holder_result() -> None:
    client = MagicMock()
    client.eval.return_value = 1
    assert release_lock(client, "k", "tok") is True
    args = client.eval.call_args.args
    assert args[0] == _UNLOCK_LUA
    assert args[1] == 1 and args[2] == "k" and args[3] == "tok"
    # token 不匹配时 Lua 返回 0，不得误删
    client.eval.return_value = 0
    assert release_lock(client, "k", "wrong") is False


def test_release_lock_swallows_redis_errors() -> None:
    client = MagicMock()
    client.eval.side_effect = RuntimeError("redis down")
    assert release_lock(client, "k", "tok") is False
