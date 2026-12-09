"""The limiter does not dial a Redis nobody declared, nor one that just refused.

A client was built on every limiter even where ``CACHE_BACKEND`` is not
``redis``, so every check dialed an address nothing listened on, failed, logged a
WARNING and only then used the process-local window. The answer the request gets
is unchanged (the window, or the configured fail-closed 503); what goes is the
doomed connect and the per-request log line.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from baselith.core.middleware.rate_limiter import _CIRCUIT_OPEN_SECONDS, RateLimiter


def _limiter(*, declared: bool, fail_mode: str = "open"):
    with (
        patch(
            "baselith.core.middleware.rate_limiter._redis_backend_declared",
            return_value=declared,
        ),
        patch("baselith.core.middleware.rate_limiter.create_redis_client") as factory,
        patch("baselith.core.middleware.rate_limiter.get_security_config") as cfg,
    ):
        cfg.return_value.rate_limit_fail_mode = fail_mode
        limiter = RateLimiter()
    return limiter, factory


def test_no_client_is_built_when_redis_is_not_declared() -> None:
    limiter, factory = _limiter(declared=False)

    factory.assert_not_called()
    assert limiter._redis is None


def test_a_client_is_built_when_redis_is_declared() -> None:
    limiter, factory = _limiter(declared=True)

    factory.assert_called_once()
    assert limiter._redis is factory.return_value


async def test_an_undeclared_limiter_enforces_on_the_local_window() -> None:
    limiter, _ = _limiter(declared=False)

    await limiter.check("k", 2, 60)
    await limiter.check("k", 2, 60)
    with pytest.raises(HTTPException) as refusal:
        await limiter.check("k", 2, 60)

    assert refusal.value.status_code == 429


async def test_an_explicit_closed_mode_still_refuses_without_a_store() -> None:
    limiter, _ = _limiter(declared=False, fail_mode="closed")

    with pytest.raises(HTTPException) as refusal:
        await limiter.check("k", 5, 60)

    assert refusal.value.status_code == 503  # the configured decision, unchanged


def _failing(limiter: RateLimiter) -> AsyncMock:
    script = AsyncMock(side_effect=ConnectionError("down"))
    limiter._redis = MagicMock()
    limiter._rate_limit_script = script
    return script


async def test_after_a_failure_redis_is_not_asked_again_for_a_few_seconds() -> None:
    limiter, _ = _limiter(declared=False)
    script = _failing(limiter)

    for _ in range(10):
        await limiter.check("k", 100, 60)

    assert script.await_count == 1
    assert 1 <= _CIRCUIT_OPEN_SECONDS <= 5


async def test_the_circuit_closes_and_redis_is_tried_again() -> None:
    limiter, _ = _limiter(declared=False)
    script = _failing(limiter)
    await limiter.check("k", 100, 60)

    limiter._redis_retry_at = 0.0  # the window elapsed
    await limiter.check("k", 100, 60)

    assert script.await_count == 2


async def test_a_closed_deployment_keeps_refusing_while_the_circuit_is_open() -> None:
    limiter, _ = _limiter(declared=False, fail_mode="closed")
    script = _failing(limiter)

    for _ in range(3):
        with pytest.raises(HTTPException) as refusal:
            await limiter.check("k", 100, 60)
        assert refusal.value.status_code == 503

    assert script.await_count == 1  # refused without dialing, same answer


async def test_the_failure_warning_is_throttled() -> None:
    limiter, _ = _limiter(declared=False)
    _failing(limiter)
    with patch("baselith.core.middleware.rate_limiter.logger") as log:
        for _ in range(5):
            limiter._redis_retry_at = 0.0  # force an attempt each time
            await limiter.check("k", 100, 60)

    assert log.warning.call_count == 1
