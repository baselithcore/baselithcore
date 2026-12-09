"""The "not denylisted" verdict is remembered for a few seconds, never longer.

Every authenticated request used to ask Redis ``EXISTS`` for the key's
tombstone. The answer "no tombstone" is now kept in process for at most
``AUTH_REVOCATION_CACHE_SECONDS`` (default 5, 0 disables), which is also the
longest a revocation made on *another* worker can go unnoticed. What must not
change: a revocation on this worker evicts at once, a read that fails is never
remembered (so a closed deployment does not stay closed past the outage, and an
open one does not stay open), and a denylisted key is always re-read.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from baselith.core.auth.api_keys import APIKeyValidator
from baselith.core.auth.types import AuthRole
from baselith.core.config.security import SecurityConfig
from baselith.core.config.token_lifecycle import TokenLifecycleConfig


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def _validator(redis, *, ttl: float = 5.0, clock=None, **cfg) -> APIKeyValidator:
    validator = APIKeyValidator(
        config=SecurityConfig(**cfg), revocation_cache_seconds=ttl
    )
    validator._redis = redis
    validator._denylist_declared = True
    if clock is not None:
        validator._clock = clock
    validator.register_key("k-123", "svc", {AuthRole.SERVICE})
    return validator


def _redis(exists=0) -> AsyncMock:
    redis = AsyncMock()
    redis.exists = AsyncMock(return_value=exists)
    return redis


async def test_a_repeat_request_within_the_window_skips_redis():
    redis = _redis()
    validator = _validator(redis)

    assert await validator.validate_key("k-123") is not None
    assert await validator.validate_key("k-123") is not None
    assert await validator.validate_key("k-123") is not None

    assert redis.exists.await_count == 1


async def test_the_verdict_expires_after_the_window():
    redis, clock = _redis(), Clock()
    validator = _validator(redis, clock=clock)

    await validator.validate_key("k-123")
    clock.now += 4.9
    await validator.validate_key("k-123")
    assert redis.exists.await_count == 1

    clock.now += 0.2  # 5.1 s after it was read
    await validator.validate_key("k-123")
    assert redis.exists.await_count == 2


async def test_a_revocation_made_elsewhere_is_seen_within_the_bound():
    redis, clock = _redis(), Clock()
    validator = _validator(redis, clock=clock)
    assert await validator.validate_key("k-123") is not None

    redis.exists.return_value = 1  # another worker revoked it
    assert await validator.validate_key("k-123") is not None  # inside the bound
    clock.now += 5.0
    assert await validator.validate_key("k-123") is None


async def test_a_local_revoke_evicts_the_verdict_immediately():
    redis = _redis()
    validator = _validator(redis)
    assert await validator.validate_key("k-123") is not None  # cached

    assert await validator.revoke_key("k-123") is True
    redis.exists.return_value = 1  # the tombstone it just wrote
    validator.register_key("k-123", "svc", {AuthRole.SERVICE})  # re-registered

    # No stale "fine" answer for the key: the tombstone is read, the key refused.
    assert await validator.validate_key("k-123") is None


async def test_a_revoke_during_an_inflight_read_is_not_overwritten():
    gate = asyncio.Event()
    redis = AsyncMock()

    async def slow_exists(_key):
        await gate.wait()
        return 0  # read taken BEFORE the tombstone was written

    redis.exists = AsyncMock(side_effect=slow_exists)
    validator = _validator(redis)

    inflight = asyncio.create_task(validator.validate_key("k-123"))
    await asyncio.sleep(0)  # the read is now pending
    await validator.revoke_key("k-123")
    gate.set()
    await inflight

    redis.exists = AsyncMock(return_value=1)
    validator.register_key("k-123", "svc", {AuthRole.SERVICE})
    assert await validator.validate_key("k-123") is None
    redis.exists.assert_awaited_once()  # the stale 0 was not remembered


async def test_a_failed_read_is_not_remembered_when_closed():
    redis = AsyncMock()
    redis.exists = AsyncMock(side_effect=ConnectionError("redis down"))
    validator = _validator(redis, API_KEY_REVOCATION_FAIL_MODE="closed")

    assert await validator.validate_key("k-123") is None
    redis.exists = AsyncMock(return_value=0)  # Redis is back
    assert await validator.validate_key("k-123") is not None


async def test_a_failed_read_is_not_remembered_when_open():
    redis = AsyncMock()
    redis.exists = AsyncMock(side_effect=ConnectionError("redis down"))
    validator = _validator(redis, API_KEY_REVOCATION_FAIL_MODE="open")

    assert await validator.validate_key("k-123") is not None  # accepted, not cached
    redis.exists = AsyncMock(return_value=1)  # it was revoked meanwhile
    assert await validator.validate_key("k-123") is None


async def test_a_denylisted_key_is_always_reread():
    redis = _redis(exists=1)
    validator = _validator(redis)

    assert await validator.validate_key("k-123") is None
    assert await validator.validate_key("k-123") is None
    assert redis.exists.await_count == 2

    redis.exists.return_value = 0  # operator reinstated it
    assert await validator.validate_key("k-123") is not None


async def test_zero_disables_the_cache():
    redis = _redis()
    validator = _validator(redis, ttl=0)

    await validator.validate_key("k-123")
    await validator.validate_key("k-123")

    assert redis.exists.await_count == 2


async def test_the_cache_holds_only_registered_keys():
    redis = _redis()
    validator = _validator(redis)

    for i in range(50):
        assert await validator.validate_key(f"unknown-{i}") is None

    redis.exists.assert_not_awaited()  # an unknown key never reaches Redis
    assert len(validator._clear_until) == 0


def test_the_bound_is_configurable_within_five_seconds():
    assert TokenLifecycleConfig().auth_revocation_cache_seconds == 5.0
    assert (
        TokenLifecycleConfig(
            AUTH_REVOCATION_CACHE_SECONDS="0"
        ).auth_revocation_cache_seconds
        == 0
    )
    with pytest.raises(ValidationError):
        TokenLifecycleConfig(AUTH_REVOCATION_CACHE_SECONDS="6")
    with pytest.raises(ValidationError):
        TokenLifecycleConfig(AUTH_REVOCATION_CACHE_SECONDS="-1")
