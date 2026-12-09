"""The audit budget's limiter calls are quiet ones.

* the over-budget check must not bump ``security_events_total{reason=
  "rate_limited"}``, which operators alert on as real throttling;
* a Redis outage must not add a warning per rejected request.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from _audit_budget_support import (
    LIMIT,
    WINDOW,
    anonymous,
    config_for,
    counter,
    hammer,
    limiter_for,
    manager_for,
    request_for,
)
from fastapi import HTTPException

from baselith.core.middleware import _quiet_log
from baselith.core.middleware._audit_budget import AuditBudget

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _durable_trail(sink: Any) -> None:
    """The budget guards a durable sink; the default logger-only trail is free."""


class TestTheBudgetDoesNotMoveTheRateLimitedMetric:
    """``rate_limited`` is what operators alert on; an audit budget is not one."""

    async def test_an_over_budget_check_does_not_count_as_rate_limited(self) -> None:
        budget, limiter = AuditBudget(), limiter_for()
        limited, suppressed = counter("rate_limited"), counter("audit_suppressed")

        admitted = [
            await budget.admit(
                limiter,
                config_for(),
                kind="unauthorized",
                source="x",
                path="/p",
                ip_address="203.0.113.9",
            )
            for _ in range(LIMIT + 6)
        ]

        assert admitted == [True] * LIMIT + [False] * 6
        assert counter("rate_limited") == limited
        assert counter("audit_suppressed") == suppressed + 6

    async def test_nor_when_the_shared_counter_is_down_and_the_mode_is_closed(
        self,
    ) -> None:
        budget, limiter = (
            AuditBudget(),
            limiter_for(redis_down=True, fail_mode="closed"),
        )
        limited = counter("rate_limited")

        for _ in range(LIMIT + 4):
            await budget.admit(
                limiter,
                config_for(),
                kind="unauthorized",
                source="x",
                path="/p",
                ip_address="203.0.113.9",
            )

        assert counter("rate_limited") == limited

    async def test_a_credentialless_flood_through_enforce_auth_leaves_it_alone(
        self, mock_security_config: Any
    ) -> None:
        manager = manager_for(mock_security_config)
        limited = counter("rate_limited")

        statuses = await hammer(
            manager,
            [request_for() for _ in range(LIMIT * 8)],
            {"user"},
            user=anonymous(),
        )

        assert statuses == [401] * (LIMIT * 8)
        assert counter("rate_limited") == limited

    async def test_a_real_request_gate_still_counts(self) -> None:
        limiter, limited = limiter_for(), counter("rate_limited")
        await limiter.check("gate", 1, WINDOW)

        with pytest.raises(HTTPException) as exc:
            await limiter.check("gate", 1, WINDOW)

        assert exc.value.status_code == 429
        assert counter("rate_limited") == limited + 1


class TestLimiterCharge:
    async def test_it_answers_instead_of_raising(self) -> None:
        limiter = limiter_for()

        answers = [await limiter.charge("k", 2, WINDOW) for _ in range(4)]

        assert answers == [True, True, False, False]

    async def test_an_unset_limit_admits_everything(self) -> None:
        limiter = limiter_for()

        assert [await limiter.charge("k", 0, WINDOW) for _ in range(3)] == [True] * 3

    async def test_fail_closed_does_not_apply_to_it(self) -> None:
        """A 503 is for a request gate; here the per-process window answers."""
        limiter = limiter_for(redis_down=True, fail_mode="closed")

        answers = [await limiter.charge("k", 2, WINDOW) for _ in range(3)]

        assert answers == [True, True, False]

    async def test_it_counts_in_redis_when_redis_answers(self) -> None:
        limiter = limiter_for()
        limiter._redis = AsyncMock()
        limiter._rate_limit_script = AsyncMock(side_effect=[[1, 0], [5, 0]])

        assert await limiter.charge("k", 2, WINDOW) is True
        assert await limiter.charge("k", 2, WINDOW) is False


class TestRedisOutageIsLoggedOncePerMinute:
    @pytest.fixture
    def clock(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
        now = {"t": 1000.0}
        monkeypatch.setattr(_quiet_log, "_monotonic", lambda: now["t"])
        return now

    @staticmethod
    def _redis_warnings(logger: MagicMock) -> list[Any]:
        return [c for c in logger.warning.call_args_list if "Redis" in c.args[0]]

    async def test_the_budget_path_warns_once_per_minute(
        self, clock: dict[str, float]
    ) -> None:
        budget = AuditBudget(clock=lambda: clock["t"])
        limiter = limiter_for(redis_down=True)
        with patch("baselith.core.middleware.rate_limiter.logger") as log:
            for _ in range(12):
                await budget.admit(
                    limiter,
                    config_for(),
                    kind="unauthorized",
                    source="x",
                    path="/p",
                    ip_address="203.0.113.9",
                )
            assert len(self._redis_warnings(log)) == 1

            clock["t"] += 61.0
            limiter._redis_retry_at = 0.0  # the 3 s circuit closed long ago
            await budget.admit(
                limiter,
                config_for(),
                kind="unauthorized",
                source="x",
                path="/p",
                ip_address="203.0.113.9",
            )
            assert len(self._redis_warnings(log)) == 2

    async def test_a_credentialless_flood_through_enforce_auth_warns_once(
        self, mock_security_config: Any, clock: dict[str, float]
    ) -> None:
        manager = manager_for(mock_security_config)
        manager.rate_limiter = limiter_for(redis_down=True)
        with patch("baselith.core.middleware.rate_limiter.logger") as log:
            statuses = await hammer(
                manager, [request_for() for _ in range(10)], {"user"}, user=anonymous()
            )

        assert statuses == [401] * 10
        assert len(self._redis_warnings(log)) == 1

    async def test_the_request_gate_warns_once_per_minute_too(
        self, clock: dict[str, float]
    ) -> None:
        limiter = limiter_for(redis_down=True)
        with patch("baselith.core.middleware.rate_limiter.logger") as log:
            for _ in range(3):
                await limiter.check("gate", 100, WINDOW)
            assert len(self._redis_warnings(log)) == 1

            clock["t"] += 61.0
            limiter._redis_retry_at = 0.0  # the 3 s circuit closed long ago
            await limiter.check("gate", 100, WINDOW)
            assert len(self._redis_warnings(log)) == 2

    async def test_a_limiter_that_breaks_outright_does_not_flood_the_log(
        self, clock: dict[str, float]
    ) -> None:
        limiter = MagicMock(charge_pair=AsyncMock(side_effect=RuntimeError("bug")))
        budget = AuditBudget()
        with patch("baselith.core.middleware._audit_budget.logger") as log:
            admitted = [
                await budget.admit(
                    limiter,
                    config_for(),
                    kind="unauthorized",
                    source="x",
                    path="/p",
                    ip_address="203.0.113.9",
                )
                for _ in range(8)
            ]

        assert admitted == [True] * 8  # the evidence is still recorded
        assert log.warning.call_count == 1
