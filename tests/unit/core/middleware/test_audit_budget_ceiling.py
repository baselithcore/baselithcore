"""A flood that rotates its sources is bounded by a per-outcome ceiling."""

from __future__ import annotations

from typing import Any

import pytest
from _audit_budget_support import LIMIT, config_for, counter, limiter_for

from baselith.core.middleware._audit_budget import (
    GLOBAL_BUDGET_FACTOR,
    MAX_SAMPLE_PATHS,
    AuditBudget,
    global_budget_limit,
)
from baselith.core.middleware.rate_limiter import RateLimiter
from baselith.core.observability import audit as audit_module

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _durable_trail(sink: Any) -> None:
    """The budget guards a durable sink; the default logger-only trail is free."""


class TestGlobalCeiling:
    async def _admit(
        self, budget: AuditBudget, limiter: RateLimiter, source: str, kind: str
    ) -> bool:
        return await budget.admit(
            limiter,
            config_for(),
            kind=kind,
            source=source,
            path="/secure",
            ip_address="203.0.113.9",
        )

    def test_the_ceiling_derives_from_the_existing_setting(self) -> None:
        assert GLOBAL_BUDGET_FACTOR > 1
        assert (
            global_budget_limit(config_for(7), "unauthorized")
            == 7 * GLOBAL_BUDGET_FACTOR
        )
        assert global_budget_limit(config_for(7), "forbidden") == (
            7 * 5 * GLOBAL_BUDGET_FACTOR
        )

    async def test_a_rotating_source_flood_is_bounded_by_the_ceiling(
        self, sink: Any
    ) -> None:
        budget, limiter = AuditBudget(), limiter_for()
        ceiling = LIMIT * GLOBAL_BUDGET_FACTOR

        admitted = [
            await self._admit(budget, limiter, f"src-{n}", "unauthorized")
            for n in range(ceiling + 7)
        ]

        assert admitted == [True] * ceiling + [False] * 7
        budget.drain()
        await audit_module.flush_pending_audit_events()
        (event,) = sink.events
        assert event.action == "unauthorized_suppressed"
        assert event.details["scope"] == "all_sources"
        assert event.details["suppressed"] == 7
        assert event.details["source"] == "*"
        assert event.details["budget"] == ceiling
        assert len(event.details["sources"]) == MAX_SAMPLE_PATHS
        assert "across all sources" in event.details["summary"]

    async def test_a_noisy_source_does_not_spend_the_ceiling(self) -> None:
        budget, limiter = AuditBudget(), limiter_for()
        for _ in range(LIMIT * GLOBAL_BUDGET_FACTOR * 5):
            await self._admit(budget, limiter, "noisy", "unauthorized")

        # Only the rows the noisy source was allowed to write counted.
        others = [
            await self._admit(budget, limiter, f"src-{n}", "unauthorized")
            for n in range(LIMIT * GLOBAL_BUDGET_FACTOR - LIMIT)
        ]

        assert others == [True] * len(others)

    async def test_each_outcome_has_its_own_ceiling(self) -> None:
        budget, limiter = AuditBudget(), limiter_for()
        for n in range(LIMIT * GLOBAL_BUDGET_FACTOR + 3):
            await self._admit(budget, limiter, f"src-{n}", "unauthorized")

        assert await self._admit(budget, limiter, "fresh", "unauthorized") is False
        assert await self._admit(budget, limiter, "fresh", "invalid_credential")
        assert await self._admit(budget, limiter, "fresh", "forbidden")

    async def test_the_ceiling_does_not_move_the_rate_limited_metric(self) -> None:
        budget, limiter, limited = AuditBudget(), limiter_for(), counter("rate_limited")

        for n in range(LIMIT * GLOBAL_BUDGET_FACTOR + 5):
            await self._admit(budget, limiter, f"src-{n}", "unauthorized")

        assert counter("rate_limited") == limited
