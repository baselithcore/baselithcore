"""The limit is on silence: a dependency that is producing is not cut off."""

from __future__ import annotations

import asyncio

import pytest

from baselith.core.resilience import CircuitBreaker, CircuitState
from baselith.core.resilience.dependency_timeout import (
    dependency_timeout,
    lift_dependency_timeout,
    restart_dependency_timeout,
)

LIMIT = 0.25


async def test_a_silent_dependency_is_cut_off() -> None:
    with pytest.raises(TimeoutError):
        async with dependency_timeout(LIMIT):
            await asyncio.sleep(3600)


async def test_each_sign_of_life_restarts_the_limit() -> None:
    async with dependency_timeout(LIMIT):
        for _ in range(4):
            await asyncio.sleep(LIMIT * 0.6)
            restart_dependency_timeout()


async def test_silence_after_a_sign_of_life_is_still_bounded() -> None:
    with pytest.raises(TimeoutError):
        async with dependency_timeout(LIMIT):
            restart_dependency_timeout()
            await asyncio.sleep(3600)


async def test_a_lifted_limit_no_longer_applies() -> None:
    async with dependency_timeout(LIMIT):
        lift_dependency_timeout()
        restart_dependency_timeout()  # does not bring it back
        await asyncio.sleep(LIMIT * 2)


async def test_both_do_nothing_outside_a_limit() -> None:
    restart_dependency_timeout()
    lift_dependency_timeout()


async def test_both_do_nothing_once_the_limit_has_expired() -> None:
    with pytest.raises(TimeoutError):
        async with dependency_timeout(0.01):
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                restart_dependency_timeout()
                lift_dependency_timeout()
                raise


async def test_a_limit_that_does_not_count_leaves_the_breaker_alone() -> None:
    breaker = CircuitBreaker("uncounted", fail_max=1)
    with pytest.raises(TimeoutError):
        async with dependency_timeout(0.01, counts=False):
            await breaker.async_call(asyncio.sleep, 3600)
    assert breaker.state == CircuitState.CLOSED
