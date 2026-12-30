"""Closing a stream behind a circuit breaker closes the stream it wraps, at once."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from baselith.core.resilience.circuit_breaker import CircuitBreaker, CircuitState


async def test_an_early_close_reaches_the_wrapped_generator() -> None:
    breaker = CircuitBreaker("stream-close", fail_max=2, reset_timeout=60)
    released: list[str] = []

    @breaker
    async def stream() -> AsyncIterator[int]:
        try:
            yield 1
            yield 2
        finally:
            released.append("released")

    wrapped = stream()
    assert await wrapped.__anext__() == 1
    await wrapped.aclose()
    # Without ``aclosing`` this list is still empty here: the inner generator is
    # only finalised by the garbage collector, some loop turns later, and a
    # provider's HTTP response stays open until then.
    assert released == ["released"]
    assert breaker.get_stats()["total_failures"] == 0  # abandoned: nothing recorded


async def test_outcomes_are_recorded_as_before() -> None:
    breaker = CircuitBreaker("stream-outcomes", fail_max=1, reset_timeout=60)

    @breaker
    async def good() -> AsyncIterator[str]:
        yield "a"

    @breaker
    async def bad() -> AsyncIterator[str]:
        yield "a"
        raise RuntimeError("mid-stream")

    assert [item async for item in good()] == ["a"]
    assert breaker.state == CircuitState.CLOSED
    with pytest.raises(RuntimeError, match="mid-stream"):
        async for _ in bad():
            pass
    assert breaker.state == CircuitState.OPEN
