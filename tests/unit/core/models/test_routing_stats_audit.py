"""A learned routing override is audited when the decision changes, not per call."""

from __future__ import annotations

import threading

import pytest

from baselith.core.models.routing import Complexity, TaskCategory
from baselith.core.models.routing_stats import LearnedModelRouter, RoutingScoreboard
from baselith.core.observability import audit as audit_module
from baselith.core.observability.audit import (
    AuditEventType,
    flush_pending_audit_events,
)

pytestmark = [pytest.mark.unit]

SUMMARIZATION = TaskCategory.SUMMARIZATION
INCUMBENT = "claude-haiku-4-5"
CHALLENGER = "claude-sonnet-5"
OTHER_CHALLENGER = "claude-opus-5"


def _feed(board, category, model, *, attempts, successes):
    for i in range(attempts):
        board.record(category, model, success=i < successes)


def _board() -> RoutingScoreboard:
    """Incumbent 12/20, challenger 20/20: a confident override of the incumbent."""
    board = RoutingScoreboard(min_samples=10, margin=0.05)
    _feed(board, SUMMARIZATION, INCUMBENT, attempts=20, successes=12)
    _feed(board, SUMMARIZATION, CHALLENGER, attempts=20, successes=20)
    return board


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list = []

    async def write(self, event) -> None:
        self.events.append(event)

    def of(self, *types: AuditEventType) -> list:
        return [e for e in self.events if e.event_type in types]


@pytest.fixture
def audit_sink(monkeypatch):
    sink = _RecordingSink()
    logger = audit_module.AuditLogger(sinks=[sink])
    monkeypatch.setattr(audit_module, "get_audit_logger", lambda: logger)
    return sink


class TestSelectDecisionsArePinned:
    """Characterization: auditing must not move a single routing decision."""

    @staticmethod
    def _decision(router, *args, **kwargs):
        d = router.select(*args, **kwargs)
        return (d.model_id, d.rule, d.category, d.complexity)

    def test_the_decision_table_is_unchanged(self):
        no_board = LearnedModelRouter()
        empty = LearnedModelRouter(scoreboard=RoutingScoreboard())
        learned = LearnedModelRouter(scoreboard=_board())

        assert self._decision(no_board, TaskCategory.PLANNING) == (
            "claude-opus-5",
            "primary",
            TaskCategory.PLANNING,
            Complexity.MEDIUM,
        )
        assert self._decision(empty, TaskCategory.PLANNING)[:2] == (
            "claude-opus-5",
            "primary",
        )
        assert self._decision(empty, TaskCategory.EXECUTION, Complexity.COMPLEX)[1] == (
            "complexity_upgrade"
        )
        assert self._decision(learned, SUMMARIZATION) == (
            CHALLENGER,
            "learned_override",
            SUMMARIZATION,
            Complexity.MEDIUM,
        )
        # A category the scoreboard has never seen stays on policy.
        assert self._decision(learned, TaskCategory.CLASSIFICATION)[1] == "primary"
        # The cost guard still refuses an over-budget challenger.
        budgeted = self._decision(learned, SUMMARIZATION, max_cost_per_1k_usd=0.005)
        assert budgeted[0] == INCUMBENT and budgeted[1] != "learned_override"


class TestTheDecisionChanges:
    async def test_an_override_emits_one_apply_with_before_and_after(self, audit_sink):
        router = LearnedModelRouter(scoreboard=_board())

        decision = router.select(SUMMARIZATION)
        await flush_pending_audit_events()

        assert decision.rule == "learned_override"
        (event,) = audit_sink.of(AuditEventType.SELF_MODIFY_APPLY)
        assert event.resource == "routing:summarization"
        assert event.action == "routing.override"
        assert event.details["before"] == INCUMBENT
        assert event.details["after"] == CHALLENGER
        assert event.details["actor"] == "system:routing_scoreboard"
        assert event.details["reason"]
        assert event.details["challenger_stats"]["attempts"] == 20
        assert event.details["incumbent_stats"]["success_rate"] == 0.6
        assert event.details["margin"] == 0.05
        assert event.details["min_samples"] == 10
        assert event.user_id == "system:routing_scoreboard"

    async def test_repeating_the_same_decision_emits_nothing_more(self, audit_sink):
        router = LearnedModelRouter(scoreboard=_board())

        for _ in range(5):
            router.select(SUMMARIZATION)
        await flush_pending_audit_events()

        assert len(audit_sink.of(AuditEventType.SELF_MODIFY_APPLY)) == 1
        assert audit_sink.of(AuditEventType.SELF_MODIFY_ROLLBACK) == []

    async def test_recording_a_sample_emits_nothing(self, audit_sink):
        board = RoutingScoreboard(min_samples=10, margin=0.05)
        _feed(board, SUMMARIZATION, CHALLENGER, attempts=50, successes=50)
        await flush_pending_audit_events()

        assert audit_sink.events == []

    async def test_a_scoreboard_that_never_overrides_emits_nothing(self, audit_sink):
        router = LearnedModelRouter(scoreboard=RoutingScoreboard())
        for _ in range(10):
            router.select(TaskCategory.PLANNING)
        await flush_pending_audit_events()

        assert audit_sink.events == []

    async def test_reverting_to_the_static_choice_emits_a_rollback(self, audit_sink):
        board = _board()
        router = LearnedModelRouter(scoreboard=board)
        router.select(SUMMARIZATION)

        # The challenger degrades: 20 failures take it from 1.0 to 0.5, below
        # the incumbent's 0.6 plus the margin.
        _feed(board, SUMMARIZATION, CHALLENGER, attempts=20, successes=0)
        decision = router.select(SUMMARIZATION)
        router.select(SUMMARIZATION)
        await flush_pending_audit_events()

        assert decision.model_id == INCUMBENT and decision.rule != "learned_override"
        (event,) = audit_sink.of(AuditEventType.SELF_MODIFY_ROLLBACK)
        assert event.action == "routing.override_revert"
        assert event.details["before"] == CHALLENGER
        assert event.details["after"] == INCUMBENT
        assert event.details["actor"] == "system:routing_scoreboard"
        assert len(audit_sink.of(AuditEventType.SELF_MODIFY_APPLY)) == 1

    async def test_moving_from_one_challenger_to_another_emits_an_apply(
        self, audit_sink
    ):
        board = _board()
        _feed(board, SUMMARIZATION, OTHER_CHALLENGER, attempts=20, successes=20)
        router = LearnedModelRouter(scoreboard=board)
        assert router.select(SUMMARIZATION).model_id == CHALLENGER

        _feed(board, SUMMARIZATION, CHALLENGER, attempts=20, successes=0)
        assert router.select(SUMMARIZATION).model_id == OTHER_CHALLENGER
        await flush_pending_audit_events()

        applies = audit_sink.of(AuditEventType.SELF_MODIFY_APPLY)
        assert [(e.details["before"], e.details["after"]) for e in applies] == [
            (INCUMBENT, CHALLENGER),
            (CHALLENGER, OTHER_CHALLENGER),
        ]

    async def test_a_budgeted_call_the_guard_refuses_emits_nothing(self, audit_sink):
        router = LearnedModelRouter(scoreboard=_board())
        board = router.scoreboard
        _feed(board, SUMMARIZATION, OTHER_CHALLENGER, attempts=20, successes=20)

        decision = router.select(SUMMARIZATION, max_cost_per_1k_usd=0.005)
        await flush_pending_audit_events()

        assert decision.model_id == INCUMBENT
        assert audit_sink.events == []


class TestAuditingNeverChangesTheDecision:
    def test_select_returns_the_same_decision_when_the_sink_raises(self, monkeypatch):
        import baselith.core.models.routing_stats as module

        def boom(*args, **kwargs):
            raise RuntimeError("audit unavailable")

        monkeypatch.setattr(module, "audit_self_modification", boom)
        router = LearnedModelRouter(scoreboard=_board())

        decision = router.select(SUMMARIZATION)

        assert (decision.model_id, decision.rule) == (CHALLENGER, "learned_override")

    def test_select_from_a_worker_thread_without_a_loop_still_decides(self):
        router = LearnedModelRouter(scoreboard=_board())
        results: list[str] = []

        def work() -> None:
            results.append(router.select(SUMMARIZATION).model_id)

        thread = threading.Thread(target=work)
        thread.start()
        thread.join(timeout=10)

        assert results == [CHALLENGER]

    def test_concurrent_selects_emit_one_event_per_transition(self, monkeypatch):
        import baselith.core.models.routing_stats as module

        calls: list[dict] = []
        lock = threading.Lock()

        def fake(event, **kwargs):
            with lock:
                calls.append({"event": event, **kwargs})

        monkeypatch.setattr(module, "audit_self_modification", fake)
        router = LearnedModelRouter(scoreboard=_board())
        barrier = threading.Barrier(8)

        def work() -> None:
            barrier.wait()
            for _ in range(50):
                router.select(SUMMARIZATION)

        threads = [threading.Thread(target=work) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        assert len(calls) == 1
        assert calls[0]["event"] is AuditEventType.SELF_MODIFY_APPLY

    def test_a_thousand_unchanged_selects_never_call_the_helper(self, monkeypatch):
        import baselith.core.models.routing_stats as module

        calls: list[object] = []
        monkeypatch.setattr(
            module, "audit_self_modification", lambda *a, **k: calls.append(1)
        )
        router = LearnedModelRouter(scoreboard=RoutingScoreboard())

        for _ in range(1000):
            router.select(TaskCategory.PLANNING)

        assert calls == []

    def test_the_remembered_decisions_are_bounded(self):
        router = LearnedModelRouter(scoreboard=_board())

        for i in range(2000):
            router.select(SUMMARIZATION, max_cost_per_1k_usd=1.0 + i)

        assert len(router._effective) <= 512
