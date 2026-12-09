"""An admin Basic check costs one or two Redis round trips, not seven.

The lockout counter and the global throttle flag are read together (one
``MGET``), the check is not repeated for a request that just made it, and a
success does not delete a counter that was just read as absent. What must not
change: the counter still trips, the check inside the KDF slot still runs, a
source the throttle has not seen cannot slip through, and an unreadable store
is still handled by the fail mode.
"""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

import baselith.plugins.api_routers.metrics as metrics_mod
from baselith.core.middleware import _admin_auth
from baselith.core.middleware._admin_auth import authenticate_admin_basic
from baselith.core.middleware.security import SecurityManager

IP = "203.0.113.9"


class CountingRedis:
    """A dict-backed Redis double that records every command it is sent."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.calls: list[str] = []
        self.down = False

    def _hit(self, name: str) -> None:
        self.calls.append(name)
        if self.down:
            raise ConnectionError("redis down")

    async def mget(self, keys):
        self._hit("mget")
        return [self.data.get(key) for key in keys]

    async def get(self, key):
        self._hit("get")
        return self.data.get(key)

    async def exists(self, key):
        self._hit("exists")
        return int(key in self.data)

    async def set(self, key, value, ex=None, nx=False):
        self._hit("set")
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def delete(self, *keys):
        self._hit("delete")
        return sum(self.data.pop(k, None) is not None for k in keys)

    def register_script(self, _source):
        redis = self

        async def script(*, keys, args):
            redis._hit("eval")
            redis.data[keys[0]] = str(int(redis.data.get(keys[0], 0)) + 1)
            return int(redis.data[keys[0]])

        return script


@pytest.fixture(autouse=True)
def _frozen_window(monkeypatch):
    limiter_module = importlib.import_module("baselith.core.middleware.rate_limiter")
    monkeypatch.setattr(limiter_module, "_window_position", lambda window: (1000, 5.0))
    _admin_auth._kdf_slot = None


@pytest.fixture
def redis():
    return CountingRedis()


@pytest.fixture
def manager(mock_security_config: MagicMock, redis):
    mock_security_config.admin_user = "admin"
    with patch("baselith.core.middleware.rate_limiter.create_redis_client") as factory:
        factory.return_value = None
        m = SecurityManager(mock_security_config)
    m.rate_limiter._redis = redis
    m.verify_admin_password = MagicMock(side_effect=lambda pw: pw == "right")
    with patch(
        "baselith.core.middleware.security.get_security_manager", return_value=m
    ):
        yield m


def _lockout_key(manager) -> str:
    return f"{manager.rate_limiter._prefix}admin_lockout:{IP}"


async def _known(manager, redis) -> None:
    """The steady state: this source already signed in once (its first success
    writes the known-source marker, later ones do not)."""
    await manager.remember_admin_source(IP)
    redis.calls.clear()


async def test_a_good_login_is_two_reads_and_no_delete(manager, redis):
    await _known(manager, redis)
    assert await authenticate_admin_basic(IP, "admin", "right") is True

    # The up-front check and the one inside the KDF slot, one MGET each.
    assert redis.calls == ["mget", "mget"]


async def test_the_scrape_path_does_not_ask_the_lockout_twice(manager, redis):
    await _known(manager, redis)
    seen = await manager.check_admin_lockout(IP)
    redis.calls.clear()

    ok = await authenticate_admin_basic(
        IP, "admin", "right", lockout_checked=True, failures_seen=seen
    )

    assert ok is True
    assert redis.calls == ["mget"]  # only the in-slot re-check


async def test_the_in_slot_recheck_is_never_skipped(manager, redis):
    seen = await manager.check_admin_lockout(IP)
    # Failures land while this request queues for a KDF slot.
    redis.data[_lockout_key(manager)] = "5"

    with pytest.raises(HTTPException) as refusal:
        await authenticate_admin_basic(
            IP, "admin", "right", lockout_checked=True, failures_seen=seen
        )

    assert refusal.value.status_code == 429
    manager.verify_admin_password.assert_not_called()


async def test_a_counter_on_record_is_still_cleared_by_a_success(manager, redis):
    redis.data[_lockout_key(manager)] = "3"

    assert await authenticate_admin_basic(IP, "admin", "right") is True

    assert "delete" in redis.calls
    assert _lockout_key(manager) not in redis.data


async def test_five_failures_still_lock_the_source(manager, redis):
    for _ in range(5):
        assert await authenticate_admin_basic(IP, "admin", "wrong") is False

    with pytest.raises(HTTPException) as refusal:
        await authenticate_admin_basic(IP, "admin", "right")

    assert refusal.value.status_code == 429


async def test_a_source_never_seen_cannot_pass_a_tripped_throttle(manager, redis):
    throttle = manager._global_throttle()
    redis.data[throttle.tripped_key(manager.rate_limiter)] = "1"

    with pytest.raises(HTTPException) as refusal:
        await authenticate_admin_basic("198.51.100.77", "admin", "right")

    assert refusal.value.status_code == 429
    manager.verify_admin_password.assert_not_called()


async def test_a_known_source_is_served_while_the_throttle_is_tripped(manager, redis):
    throttle = manager._global_throttle()
    await manager.remember_admin_source(IP)
    redis.data[throttle.tripped_key(manager.rate_limiter)] = "1"

    assert await authenticate_admin_basic(IP, "admin", "right") is True


async def test_an_unreadable_store_still_falls_back_to_process_memory(manager, redis):
    redis.down = True

    assert await authenticate_admin_basic(IP, "admin", "right") is True
    # The failure counter keeps counting in memory: five wrong guesses lock.
    for _ in range(5):
        assert await authenticate_admin_basic(IP, "admin", "wrong") is False
    with pytest.raises(HTTPException) as refusal:
        await authenticate_admin_basic(IP, "admin", "right")
    assert refusal.value.status_code == 429


async def test_the_metrics_scrape_costs_two_round_trips(manager, redis):
    await _known(manager, redis)
    request = SimpleNamespace(client=SimpleNamespace(host=IP))
    credentials = SimpleNamespace(username="admin", password="right")
    config = SimpleNamespace(
        metrics_username="metrics", metrics_password=None, metrics_auth_required=True
    )
    with patch.object(metrics_mod, "get_security_config", lambda: config):
        await metrics_mod._authenticate(request, credentials)

    assert redis.calls == ["mget", "mget"]  # was 7 (4 reads, 2 exists, 1 delete)
