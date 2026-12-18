"""A dependency that answered "no" is not down.

Five rejected structured-output schemas from one page (an HTTP 400 each) opened
the Anthropic breaker, and the next caller's chat turn then failed with
``anthropic (circuit_open)`` although the provider was healthy throughout.
"""

import time

import pytest

from baselith.core.resilience.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerError,
    CircuitState,
)
from baselith.core.services.llm.errors import (
    LLMClientError,
    LLMRefusalError,
    LLMServerError,
)


class _Neutral(Exception):
    breaker_neutral = True


def _raise(exc):
    raise exc


def test_neutral_failures_never_open_the_circuit():
    cb = CircuitBreaker(name="neutral", fail_max=2)
    for _ in range(10):
        with pytest.raises(_Neutral):
            cb.call(_raise, _Neutral())
    assert cb.state == CircuitState.CLOSED
    assert cb.get_stats()["total_failures"] == 0


def test_a_neutral_answer_does_not_clear_a_streak_of_real_failures():
    """A caller's bad requests must not keep a degraded provider's breaker shut."""
    cb = CircuitBreaker(name="streak", fail_max=2)
    with pytest.raises(RuntimeError):
        cb.call(_raise, RuntimeError("down"))
    with pytest.raises(_Neutral):
        cb.call(_raise, _Neutral())
    with pytest.raises(RuntimeError):
        cb.call(_raise, RuntimeError("down"))
    assert cb.state == CircuitState.OPEN


def _half_open(name: str) -> CircuitBreaker:
    cb = CircuitBreaker(name=name, fail_max=1, reset_timeout=1, half_open_max=1)
    with pytest.raises(RuntimeError):
        cb.call(_raise, RuntimeError("down"))
    with pytest.raises(CircuitBreakerError):
        cb.call(lambda: None)
    cb._stats.last_failure_time = time.time() - 2
    assert cb.state == CircuitState.HALF_OPEN
    return cb


def test_a_neutral_probe_neither_closes_nor_strands_a_half_open_circuit():
    cb = _half_open("probe")
    # The probe slot is handed back each time: were it kept, the second call
    # would be refused ("half-open limit") and the circuit never recover.
    for _ in range(3):
        with pytest.raises(_Neutral):
            cb.call(_raise, _Neutral())
        assert cb.state == CircuitState.HALF_OPEN
    assert cb.call(lambda: "up") == "up"
    assert cb.state == CircuitState.CLOSED


def test_a_real_failure_after_a_neutral_probe_reopens_the_circuit():
    cb = _half_open("probe-fail")
    with pytest.raises(_Neutral):
        cb.call(_raise, _Neutral())
    with pytest.raises(RuntimeError):
        cb.call(_raise, RuntimeError("still down"))
    assert cb.state == CircuitState.OPEN


@pytest.mark.asyncio
async def test_async_and_real_failures_still_count():
    cb = CircuitBreaker(name="async", fail_max=2)

    async def fail(exc):
        raise exc

    for _ in range(3):
        with pytest.raises(LLMClientError):
            await cb.async_call(fail, LLMClientError("bad schema", status_code=400))
    assert cb.state == CircuitState.CLOSED
    for _ in range(2):
        with pytest.raises(LLMServerError):
            await cb.async_call(fail, LLMServerError("boom", status_code=503))
    assert cb.state == CircuitState.OPEN


def test_the_llm_taxonomy_marks_answers_not_outages():
    assert LLMClientError.breaker_neutral is True
    assert LLMRefusalError.breaker_neutral is True
    assert getattr(LLMServerError, "breaker_neutral", False) is False
