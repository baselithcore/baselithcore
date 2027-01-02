"""A call that ends without an answer must not strand a half-open circuit.

A probe slot is taken when a half-open circuit admits a call. Every way out of
that call gives it back or settles the circuit: a caller who cancels, a stream
closed early, a stream nobody closes. A dependency cut off by the time limit it
was given counts as a failure; a caller who walks away does not.
"""

from __future__ import annotations

import asyncio
import gc
import time
from collections.abc import AsyncIterator

import pytest

from baselith.core.resilience.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerError,
    CircuitState,
)
from baselith.core.resilience.dependency_timeout import dependency_timeout


def _half_open(name: str, *, reset_timeout: int = 60) -> CircuitBreaker:
    """A breaker one call away from closing, with a single probe slot."""
    cb = CircuitBreaker(
        name=name, fail_max=1, reset_timeout=reset_timeout, half_open_max=1
    )
    with pytest.raises(RuntimeError):
        cb.call(_raise, RuntimeError("down"))
    cb._stats.last_failure_time = time.time() - reset_timeout - 1
    assert cb.state == CircuitState.HALF_OPEN
    return cb


def _raise(exc: BaseException) -> None:
    raise exc


async def _hang() -> str:
    await asyncio.sleep(3600)
    return "never"


async def _up() -> str:
    return "up"


async def _cancel_in_flight(coro) -> None:
    task = asyncio.create_task(coro)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


class TestACallerWhoCancels:
    async def test_gives_the_half_open_slot_back(self) -> None:
        cb = _half_open("cancel-probe")
        for _ in range(3):
            await _cancel_in_flight(cb.async_call(_hang))
            assert cb.state == CircuitState.HALF_OPEN
        assert await cb.async_call(_up) == "up"
        assert cb.state == CircuitState.CLOSED

    async def test_is_not_a_failure_of_the_dependency(self) -> None:
        cb = CircuitBreaker(name="cancel-closed", fail_max=1)
        for _ in range(3):
            await _cancel_in_flight(cb.async_call(_hang))
        assert cb.state == CircuitState.CLOSED
        assert cb.get_stats()["total_failures"] == 0

    async def test_is_not_a_failure_on_the_context_manager_either(self) -> None:
        cb = CircuitBreaker(name="cancel-context", fail_max=1)

        async def guarded() -> None:
            async with cb:
                await _hang()

        await _cancel_in_flight(guarded())
        assert cb.state == CircuitState.CLOSED

    async def test_is_not_a_failure_inside_an_unexpired_time_limit(self) -> None:
        cb = CircuitBreaker(name="cancel-in-limit", fail_max=1)

        async def bounded() -> None:
            async with dependency_timeout(60):
                await cb.async_call(_hang)

        await _cancel_in_flight(bounded())
        assert cb.state == CircuitState.CLOSED

    async def test_an_enclosing_deadline_of_the_caller_is_not_a_failure(self) -> None:
        """``asyncio.timeout`` around the call is the caller's own limit."""
        cb = CircuitBreaker(name="caller-deadline", fail_max=1)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await cb.async_call(_hang)
        assert cb.state == CircuitState.CLOSED


def test_an_interrupt_gives_the_half_open_slot_back() -> None:
    cb = _half_open("interrupt")
    with pytest.raises(KeyboardInterrupt):
        cb.call(_raise, KeyboardInterrupt())
    assert cb.call(lambda: "up") == "up"
    assert cb.state == CircuitState.CLOSED


class TestADependencyCutByItsTimeLimit:
    async def test_counts_as_a_failure(self) -> None:
        cb = CircuitBreaker(name="cut", fail_max=2)
        for _ in range(2):
            with pytest.raises(TimeoutError):
                async with dependency_timeout(0.01):
                    await cb.async_call(_hang)
        assert cb.state == CircuitState.OPEN
        assert cb.get_stats()["total_failures"] == 2

    async def test_reopens_a_half_open_circuit(self) -> None:
        cb = _half_open("cut-probe")
        with pytest.raises(TimeoutError):
            async with dependency_timeout(0.01):
                await cb.async_call(_hang)
        assert cb.state == CircuitState.OPEN

    async def test_counts_through_the_context_manager(self) -> None:
        cb = CircuitBreaker(name="cut-context", fail_max=1)
        with pytest.raises(TimeoutError):
            async with dependency_timeout(0.01), cb:
                await _hang()
        assert cb.state == CircuitState.OPEN

    async def test_counts_on_a_stream_that_produces_nothing(self) -> None:
        cb = CircuitBreaker(name="cut-stream", fail_max=1)

        @cb
        async def stream() -> AsyncIterator[str]:
            await _hang()
            yield "never"

        with pytest.raises(TimeoutError):
            async with dependency_timeout(0.01):
                await anext(stream())
        assert cb.state == CircuitState.OPEN

    async def test_no_limit_is_a_no_op(self) -> None:
        cb = CircuitBreaker(name="no-limit", fail_max=1)
        async with dependency_timeout(None):
            assert await cb.async_call(_up) == "up"


class TestAStreamThatIsNotReadToTheEnd:
    @staticmethod
    def _stream(cb: CircuitBreaker):
        @cb
        async def stream() -> AsyncIterator[str]:
            yield "a"
            yield "b"

        return stream

    async def test_closed_early_gives_the_slot_back(self) -> None:
        cb = _half_open("closed-stream")
        stream = self._stream(cb)
        for _ in range(3):
            probe = stream()
            assert await anext(probe) == "a"
            await probe.aclose()
            assert cb.state == CircuitState.HALF_OPEN
        assert [item async for item in stream()] == ["a", "b"]
        assert cb.state == CircuitState.CLOSED

    async def test_dropped_without_a_close_gives_the_slot_back(self) -> None:
        cb = _half_open("dropped-stream")
        stream = self._stream(cb)
        probe = stream()
        assert await anext(probe) == "a"
        del probe
        gc.collect()
        for _ in range(5):  # the event loop closes a collected generator
            await asyncio.sleep(0)
        assert [item async for item in stream()] == ["a", "b"]

    async def test_a_call_that_cannot_start_gives_the_slot_back(self) -> None:
        cb = _half_open("bad-arguments")
        stream = self._stream(cb)
        with pytest.raises(TypeError):
            await anext(stream("unexpected argument"))
        # The probe was spent on a call that failed, so the circuit reopens:
        # what it must not do is stay half-open with no slot left.
        assert cb.state == CircuitState.OPEN

    async def test_held_open_forever_does_not_block_recovery(self) -> None:
        """A consumer paused on a probe stream holds the slot for one window."""
        cb = _half_open("paused-stream", reset_timeout=30)
        stream = self._stream(cb)
        probe = stream()
        assert await anext(probe) == "a"
        with pytest.raises(CircuitBreakerError, match="half-open limit"):
            await cb.async_call(_up)
        cb._last_probe_time = time.time() - 31
        assert await cb.async_call(_up) == "up"
        assert cb.state == CircuitState.CLOSED
        await probe.aclose()


async def test_a_call_admitted_before_the_trip_gives_back_no_slot() -> None:
    """Only the call that took a probe slot may return it."""
    cb = CircuitBreaker(name="late", fail_max=1, reset_timeout=60, half_open_max=1)
    early = asyncio.create_task(cb.async_call(_hang))  # admitted while closed
    await asyncio.sleep(0)
    with pytest.raises(RuntimeError):
        cb.call(_raise, RuntimeError("down"))
    cb._stats.last_failure_time = time.time() - 61
    probe = asyncio.create_task(cb.async_call(_hang))  # takes the only slot
    await asyncio.sleep(0)

    early.cancel()
    with pytest.raises(asyncio.CancelledError):
        await early
    with pytest.raises(CircuitBreakerError, match="half-open limit"):
        await cb.async_call(_up)

    probe.cancel()
    with pytest.raises(asyncio.CancelledError):
        await probe
    assert await cb.async_call(_up) == "up"
