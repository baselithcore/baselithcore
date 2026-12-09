"""Rejections nothing else meters must not write unbounded audit rows.

A credential-less 401 is deliberately not charged to the ``authfail`` window
(it is not a guess), and a 403 is rejected before the per-identity limiter, yet
both used to append one durable audit row per request: a ~355-byte row, a
``BEGIN IMMEDIATE`` and an fsync each, kept 180 days. They now draw on a
bounded per-source budget: the first events of a burst are recorded verbatim,
the rest are counted and written as ONE summary row per window. The HTTP
response is never changed by the budget.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from baselith.core.middleware import _audit_budget
from baselith.core.middleware._audit_budget import (
    FORBIDDEN_BUDGET_FACTOR,
    MAX_PENDING_BURSTS,
    MAX_SAMPLE_PATHS,
    AuditBudget,
    budget_limit,
    drain_audit_budgets,
)
from baselith.core.middleware._security_metrics import SECURITY_EVENTS
from baselith.core.middleware.rate_limiter import RateLimiter
from baselith.core.observability import audit as audit_module
from baselith.core.observability.audit import (
    AuditEventType,
    AuditLogger,
    FileAuditSink,
    LoggerAuditSink,
)

pytestmark = [pytest.mark.unit]

LIMIT = 3
WINDOW = 60


def _limiter(fail_mode: str = "open", redis: bool = False) -> RateLimiter:
    """A real limiter. ``redis=False``: the in-process window is the backend."""
    with patch("baselith.core.middleware.rate_limiter.get_security_config") as cfg:
        cfg.return_value.rate_limit_fail_mode = fail_mode
        limiter = RateLimiter()
    if redis:
        limiter._redis = AsyncMock()
        limiter._rate_limit_script = AsyncMock(side_effect=ConnectionError("down"))
    else:
        limiter._redis = None
    return limiter


def _config(limit: int | None = LIMIT) -> Any:
    return SimpleNamespace(
        auth_failure_limit_per_minute=limit, rate_limit_window_seconds=WINDOW
    )


def _suppressed() -> float:
    return float(SECURITY_EVENTS.labels(reason="audit_suppressed")._value.get())


async def _admit(
    budget: AuditBudget,
    limiter: RateLimiter,
    *,
    kind: str = "unauthorized",
    source: str = "203.0.113.9",
    path: str = "/secure",
    config: Any = None,
    user_id: str | None = None,
) -> bool:
    return await budget.admit(
        limiter,
        config or _config(),
        kind=kind,
        source=source,
        path=path,
        ip_address="203.0.113.9",
        user_id=user_id,
    )


@pytest.fixture(autouse=True)
def _durable_trail(sink: Any) -> None:
    """The budget guards a durable sink; the default logger-only trail is free."""


class TestBudgetLimit:
    def test_the_unauthenticated_budget_is_the_authfail_window(self) -> None:
        assert budget_limit(_config(7), "unauthorized") == 7

    def test_a_known_principals_forbidden_budget_is_more_generous(self) -> None:
        assert budget_limit(_config(7), "forbidden") == 7 * FORBIDDEN_BUDGET_FACTOR
        assert FORBIDDEN_BUDGET_FACTOR > 1

    @pytest.mark.parametrize("unset", [None, 0, -1, "20", object()])
    def test_a_disabled_authfail_window_does_not_disable_the_audit_cap(
        self, unset: Any
    ) -> None:
        """The audit sink is protected whether or not the throttle is armed."""
        assert 0 < budget_limit(_config(unset), "unauthorized") < 1000


class TestAdmission:
    async def test_the_first_events_of_a_burst_are_admitted_verbatim(self) -> None:
        budget, limiter = AuditBudget(), _limiter()

        admitted = [await _admit(budget, limiter) for _ in range(LIMIT)]

        assert admitted == [True] * LIMIT

    async def test_events_past_the_budget_are_suppressed(self) -> None:
        budget, limiter = AuditBudget(), _limiter()

        admitted = [await _admit(budget, limiter) for _ in range(LIMIT + 4)]

        assert admitted == [True] * LIMIT + [False] * 4

    async def test_one_noisy_source_does_not_spend_another_sources_budget(
        self,
    ) -> None:
        budget, limiter = AuditBudget(), _limiter()
        for _ in range(LIMIT + 5):
            await _admit(budget, limiter, source="198.51.100.1")

        assert await _admit(budget, limiter, source="198.51.100.2") is True

    async def test_the_two_outcomes_do_not_share_a_budget(self) -> None:
        budget, limiter = AuditBudget(), _limiter()
        for _ in range(LIMIT + 5):
            await _admit(budget, limiter, kind="unauthorized", source="x")

        assert await _admit(budget, limiter, kind="forbidden", source="x") is True

    async def test_a_suppressed_event_is_counted_on_the_security_counter(
        self,
    ) -> None:
        budget, limiter = AuditBudget(), _limiter()
        before = _suppressed()

        for _ in range(LIMIT + 4):
            await _admit(budget, limiter)

        assert _suppressed() == before + 4

    async def test_a_fail_closed_outage_does_not_become_a_503(self) -> None:
        """``RATE_LIMIT_FAIL_MODE=closed`` + Redis down: the limiter answers 503.

        That is right for a request gate and wrong here: the budget must not
        change the response, and must stay bounded (per-process window).
        """
        budget, limiter = AuditBudget(), _limiter("closed", redis=True)

        admitted = [await _admit(budget, limiter) for _ in range(LIMIT + 2)]

        assert admitted == [True] * LIMIT + [False] * 2

    async def test_a_limiter_that_breaks_keeps_the_evidence(self) -> None:
        limiter = MagicMock()
        limiter.charge_pair = AsyncMock(side_effect=RuntimeError("limiter bug"))

        assert await _admit(AuditBudget(), limiter) is True

    async def test_a_redis_budget_is_keyed_apart_from_the_authfail_window(
        self,
    ) -> None:
        limiter = MagicMock()
        limiter.charge_pair = AsyncMock(return_value="admitted")

        await _admit(AuditBudget(), limiter, source="203.0.113.9")

        # One round trip names both budgets: the source's, then the ceiling.
        (call,) = limiter.charge_pair.await_args_list
        keys = [call.args[0][0], call.args[1][0]]
        assert keys[0] == "auditbudget:unauthorized:203.0.113.9"
        assert keys[1] == "auditbudget-all:unauthorized"
        assert not any(k.startswith("authfail:") for k in keys)
        limiter.check.assert_not_called()


class TestOnlyADurableTrailIsBudgeted:
    async def test_a_logger_only_trail_costs_no_limiter_round_trip(self) -> None:
        previous = audit_module._audit_logger
        audit_module.set_audit_logger(AuditLogger([LoggerAuditSink()]))
        try:
            limiter = MagicMock(check=AsyncMock(), charge_pair=AsyncMock())
            admitted = [await _admit(AuditBudget(), limiter) for _ in range(LIMIT * 3)]
        finally:
            audit_module._audit_logger = previous

        assert admitted == [True] * (LIMIT * 3)
        limiter.check.assert_not_awaited()
        limiter.charge_pair.assert_not_awaited()

    async def test_a_file_sink_is_durable_and_is_budgeted(self, tmp_path: Any) -> None:
        previous = audit_module._audit_logger
        audit_module.set_audit_logger(
            AuditLogger([LoggerAuditSink(), FileAuditSink(tmp_path / "audit.jsonl")])
        )
        budget, limiter = AuditBudget(), _limiter()
        try:
            admitted = [await _admit(budget, limiter) for _ in range(LIMIT + 2)]
        finally:
            audit_module._audit_logger = previous

        assert admitted == [True] * LIMIT + [False] * 2


class TestSummaryRow:
    async def test_a_burst_writes_one_summary_not_n_rows(self, sink: Any) -> None:
        budget, limiter = AuditBudget(), _limiter()
        for _ in range(LIMIT + 6):
            await _admit(budget, limiter, path="/secure")

        budget.drain()
        await audit_module.flush_pending_audit_events()

        assert len(sink.events) == 1
        event = sink.events[0]
        assert event.event_type is AuditEventType.AUTH_FAILED
        assert event.success is False
        assert event.action == "unauthorized_suppressed"
        assert event.ip_address == "203.0.113.9"
        assert event.resource == "/secure"
        assert event.details["suppressed"] == 6
        assert event.details["window_seconds"] == WINDOW
        assert event.details["source"] == "203.0.113.9"
        assert event.details["paths"] == ["/secure"]
        assert "6 further AUTH_FAILED" in event.details["summary"]

    async def test_a_burst_inside_the_budget_writes_no_summary(self, sink: Any) -> None:
        budget, limiter = AuditBudget(), _limiter()
        for _ in range(LIMIT):
            await _admit(budget, limiter)

        budget.drain()
        await audit_module.flush_pending_audit_events()

        assert sink.events == []

    async def test_the_summary_names_the_principal_for_a_forbidden_burst(
        self, sink: Any
    ) -> None:
        budget, limiter = AuditBudget(), _limiter()
        for _ in range(LIMIT * FORBIDDEN_BUDGET_FACTOR + 2):
            await _admit(
                budget,
                limiter,
                kind="forbidden",
                source="default:alice",
                user_id="alice",
                path="/admin/x",
            )

        budget.drain()
        await audit_module.flush_pending_audit_events()

        (event,) = sink.events
        assert event.action == "forbidden_suppressed"
        assert event.user_id == "alice"
        assert event.details["suppressed"] == 2

    async def test_the_path_sample_is_bounded(self, sink: Any) -> None:
        """A path parameter makes the path attacker-chosen."""
        budget, limiter = AuditBudget(), _limiter()
        for i in range(LIMIT + MAX_SAMPLE_PATHS * 4):
            await _admit(budget, limiter, path=f"/items/{i}/" + "x" * 5000)

        budget.drain()
        await audit_module.flush_pending_audit_events()

        (event,) = sink.events
        assert len(event.details["paths"]) == MAX_SAMPLE_PATHS
        assert all(len(p) <= 256 for p in event.details["paths"])
        assert event.details["suppressed"] == MAX_SAMPLE_PATHS * 4

    async def test_the_summary_is_written_when_the_window_closes(
        self, sink: Any
    ) -> None:
        """No shutdown, no drain: the timer alone must produce the row."""
        budget, limiter = AuditBudget(), _limiter()
        config = SimpleNamespace(
            auth_failure_limit_per_minute=LIMIT, rate_limit_window_seconds=1
        )
        for _ in range(LIMIT + 2):
            await _admit(budget, limiter, config=config)
        assert sink.events == []

        await asyncio.sleep(1.2)
        await audit_module.flush_pending_audit_events()

        assert [e.details["suppressed"] for e in sink.events] == [2]

    async def test_a_new_burst_after_the_flush_gets_its_own_summary(
        self, sink: Any
    ) -> None:
        budget, limiter = AuditBudget(), _limiter()
        for _ in range(LIMIT + 1):
            await _admit(budget, limiter)
        budget.drain()
        await audit_module.flush_pending_audit_events()

        # The window is a sliding one: the in-process counters are still full,
        # so the next event is suppressed again and starts a new aggregate.
        await _admit(budget, limiter)
        budget.drain()
        await audit_module.flush_pending_audit_events()

        assert [e.details["suppressed"] for e in sink.events] == [1, 1]

    async def test_pending_aggregates_are_bounded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Many sources would also reach the outcome's ceiling; widen it so
        # this isolates the cap on per-source aggregates.
        monkeypatch.setattr(_audit_budget, "GLOBAL_BUDGET_FACTOR", 10_000)
        budget, limiter = AuditBudget(), _limiter()
        before = _suppressed()
        sources = MAX_PENDING_BURSTS + 20

        for n in range(sources):
            for _ in range(LIMIT + 1):
                await _admit(budget, limiter, source=f"src-{n}")

        assert len(budget._bursts) == MAX_PENDING_BURSTS
        # Past the cap the event is still counted, only its aggregate is dropped.
        assert _suppressed() == before + sources
        budget.drain()


class TestShutdownDrain:
    async def test_flush_pending_audit_events_writes_the_open_summaries(
        self, sink: Any
    ) -> None:
        """The lifespan teardown already awaits this; a pending summary must
        not be lost with the loop."""
        budget, limiter = AuditBudget(), _limiter()
        for _ in range(LIMIT + 3):
            await _admit(budget, limiter)

        await audit_module.flush_pending_audit_events()

        assert [e.details["suppressed"] for e in sink.events] == [3]
        assert budget._bursts == {}

    async def test_the_module_level_drain_reaches_every_live_budget(
        self, sink: Any
    ) -> None:
        first, second = AuditBudget(), AuditBudget()
        limiter = _limiter()
        for budget in (first, second):
            for _ in range(LIMIT + 1):
                await _admit(budget, limiter, source=str(id(budget)))

        drain_audit_budgets()
        await audit_module.flush_pending_audit_events()

        assert len(sink.events) == 2
