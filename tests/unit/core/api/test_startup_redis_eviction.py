"""Startup says so when the Redis behind revocation and replay state evicts keys.

An evicted revocation tombstone silently validates a revoked credential again.
Reading the policy needs ``CONFIG GET``, which managed Redis often denies: an
unreadable policy is unknown, never a warning.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from redis.exceptions import TimeoutError as RedisTimeoutError

from baselith.core.api import _redis_posture as posture
from baselith.core.api import startup_checks


class _Client:
    def __init__(
        self,
        reply: Any = None,
        error: Exception | None = None,
        close_error: BaseException | None = None,
    ) -> None:
        self._reply = reply
        self._error = error
        self._close_error = close_error
        self.closed = False

    async def config_get(self, pattern: str) -> Any:
        assert pattern == "maxmemory*"
        if self._error is not None:
            raise self._error
        return self._reply

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        self.closed = True
        if self._close_error is not None:
            raise self._close_error


def _patch(monkeypatch: pytest.MonkeyPatch, client: _Client) -> None:
    monkeypatch.setattr(posture.redis, "from_url", lambda url, **kwargs: client)


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"maxmemory": "536870912", "maxmemory-policy": "allkeys-lru"}, "allkeys-lru"),
        ({"maxmemory": "1", "maxmemory-policy": "volatile-ttl"}, "volatile-ttl"),
        ({b"maxmemory": b"512", b"maxmemory-policy": b"allkeys-lfu"}, "allkeys-lfu"),
        ({"maxmemory": "0", "maxmemory-policy": "allkeys-lru"}, None),
        ({"maxmemory": "536870912", "maxmemory-policy": "noeviction"}, None),
        ({"maxmemory": "not-a-number", "maxmemory-policy": "allkeys-lru"}, None),
        ({"maxmemory-policy": "allkeys-lru"}, None),
        ({}, None),
        (None, None),
    ],
)
async def test_only_an_evicting_capped_server_is_reported(monkeypatch, reply, expected):
    client = _Client(reply)
    _patch(monkeypatch, client)

    assert await posture.evicting_policy("redis://cache:6379/0") == expected
    assert client.closed


async def test_a_denied_config_command_is_unknown_not_a_finding(monkeypatch):
    client = _Client(
        error=RuntimeError("NOPERM this user has no permissions to run CONFIG")
    )
    _patch(monkeypatch, client)

    assert await posture.evicting_policy("redis://cache:6379/0") is None
    assert client.closed


_SLOW_CLOSE = RedisTimeoutError("Timed out closing connection after 2.0")


@pytest.mark.parametrize("error", [None, RuntimeError("NOPERM")])
async def test_a_connection_that_will_not_close_changes_no_answer(monkeypatch, error):
    reply = {"maxmemory": "512", "maxmemory-policy": "allkeys-lru"}
    client = _Client(reply, error=error, close_error=_SLOW_CLOSE)
    _patch(monkeypatch, client)

    expected = None if error else "allkeys-lru"
    assert await posture.evicting_policy("redis://cache:6379/0") == expected
    assert client.closed


async def test_a_cancelled_probe_stays_cancelled(monkeypatch):
    _patch(monkeypatch, _Client({}, close_error=asyncio.CancelledError()))

    with pytest.raises(asyncio.CancelledError):
        await posture.evicting_policy("redis://cache:6379/0")


async def test_a_redis_that_answered_is_up_though_its_connection_will_not_close(
    monkeypatch,
):
    """A slow close once stopped the whole platform from starting."""
    reply = {"maxmemory": "0", "maxmemory-policy": "noeviction"}
    _patch(monkeypatch, _Client(reply, close_error=_SLOW_CLOSE))
    reported: list[str] = []

    await startup_checks._check_redis(True, lambda msg, *a: reported.append(msg % a))

    assert reported == []


def test_the_warning_names_the_policy_and_no_credential():
    text = posture.eviction_warning("allkeys-lru")

    assert "allkeys-lru" in text
    assert "revocation" in text
    assert "redis://" not in text


@pytest.mark.parametrize(("production", "level"), [(True, "error"), (False, "info")])
async def test_startup_reports_an_evicting_redis_at_the_level_the_environment_earns(
    monkeypatch, production, level
):
    async def _ping(url: str) -> None:
        return None

    async def _policy(url: str, **kwargs: Any) -> str | None:
        return "allkeys-lru"

    async def _preflight() -> None:
        return None

    seen: dict[str, list[str]] = {"error": [], "info": [], "warning": []}
    for name, bucket in seen.items():
        monkeypatch.setattr(
            startup_checks.logger,
            name,
            lambda msg, *a, _b=bucket, **k: _b.append(str(msg)),
        )
    monkeypatch.setattr(startup_checks, "is_production_env", lambda: production)
    monkeypatch.setattr(startup_checks, "POSTGRES_ENABLED", False)
    monkeypatch.setattr(startup_checks, "CACHE_REDIS_URL", "redis://cache:6379/0")
    monkeypatch.setattr(startup_checks, "_ping_redis", _ping)
    monkeypatch.setattr(startup_checks, "evicting_policy", _policy)
    monkeypatch.setattr(
        "baselith.core.services.llm.preflight.run_llm_preflight", _preflight
    )

    await startup_checks.run_startup_health_checks()

    assert any("allkeys-lru" in line for line in seen[level])
    other = "info" if level == "error" else "error"
    assert not any("allkeys-lru" in line for line in seen[other])


async def test_an_unreachable_redis_is_not_probed_for_its_policy(monkeypatch):
    async def _ping(url: str) -> None:
        raise ConnectionError("down")

    async def _policy(url: str, **kwargs: Any) -> str | None:
        raise AssertionError("must not probe a Redis that did not answer the ping")

    async def _preflight() -> None:
        return None

    monkeypatch.setattr(startup_checks, "POSTGRES_ENABLED", False)
    monkeypatch.setattr(startup_checks, "CACHE_REDIS_URL", "redis://cache:6379/0")
    monkeypatch.setattr(startup_checks, "_ping_redis", _ping)
    monkeypatch.setattr(startup_checks, "evicting_policy", _policy)
    monkeypatch.setattr(
        "baselith.core.services.llm.preflight.run_llm_preflight", _preflight
    )

    await startup_checks.run_startup_health_checks()
