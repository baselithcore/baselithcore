"""Tests for closing the task of an agent run whose job was killed."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from rq.exceptions import AbandonedJobError

from baselith.core.orchestration import checkpoint_factory
from baselith.core.orchestration.checkpoint import Checkpoint, InMemoryCheckpointStore
from baselith.core.task_queue import job_death
from baselith.core.task_queue.job_death import JobKilledError, settle_dead_job
from baselith.core.task_queue.jobs import agent_run, agent_run_death
from baselith.core.task_queue.status import TaskStatus
from tests.unit.core.task_queue.test_agent_run_job import _Tracker, _Webhooks

pytestmark = [pytest.mark.unit]

TASK = "job-9"
AGENT_JOB = "baselith.core.task_queue.jobs.agent_run.run_agent_task"


class _DurableStore(InMemoryCheckpointStore):
    """Stands for a store other processes can read."""


@pytest.fixture
def outcome(monkeypatch):
    tracker, webhooks = _Tracker(), _Webhooks()
    tracker.mark_started(TASK)
    monkeypatch.setattr(
        "baselith.core.task_queue.status.get_task_tracker", lambda: tracker
    )
    monkeypatch.setattr(agent_run, "_get_tracker", lambda: tracker)
    monkeypatch.setattr(agent_run, "_get_webhooks", lambda: webhooks)
    return tracker, webhooks


def _store_holds(monkeypatch, store, **fields) -> None:
    import asyncio

    if store is not None and fields:
        run_id = agent_run.agent_job_run_id(TASK)
        asyncio.run(store.save(Checkpoint(run_id=run_id, **fields)))

    async def initialize():
        return store

    monkeypatch.setattr(
        checkpoint_factory, "initialize_default_checkpoint_store", initialize
    )
    monkeypatch.setattr(
        checkpoint_factory, "is_durable_store", lambda s: isinstance(s, _DurableStore)
    )


class TestSettleDeadAgentRun:
    @pytest.mark.parametrize("store", [None, InMemoryCheckpointStore()])
    def test_a_run_no_sweep_can_see_is_failed(self, outcome, monkeypatch, store):
        tracker, webhooks = outcome
        _store_holds(monkeypatch, store)

        assert agent_run_death.settle_dead_agent_run(TASK, "killed") == "failed"

        assert tracker.failed == [(TASK, "killed")]
        assert webhooks.emitted == [
            ("agent.failed", {"task_id": TASK, "error": "killed"})
        ]

    def test_a_run_the_sweep_will_end_is_left_alone(self, outcome, monkeypatch):
        tracker, webhooks = outcome
        _store_holds(monkeypatch, _DurableStore(), status="running")

        result = agent_run_death.settle_dead_agent_run(TASK, "killed")

        assert result == "left_to_recovery"
        assert tracker.failed == [] and webhooks.emitted == []

    def test_with_every_sweep_off_the_run_is_failed(self, outcome, monkeypatch):
        tracker, _ = outcome
        _store_holds(monkeypatch, _DurableStore(), status="running")
        monkeypatch.setattr(checkpoint_factory, "auto_resume_enabled", lambda _s: False)
        monkeypatch.setattr(
            "baselith.core.config.orchestration.get_orchestration_config",
            lambda: SimpleNamespace(recovery_stale_sweep_enabled=False),
        )

        assert agent_run_death.settle_dead_agent_run(TASK, "killed") == "failed"
        assert tracker.failed == [(TASK, "killed")]

    def test_a_run_recovery_gave_up_on_is_failed_with_its_reason(
        self, outcome, monkeypatch
    ):
        tracker, _ = outcome
        _store_holds(monkeypatch, _DurableStore(), status="failed", error="stale: 31m")

        assert agent_run_death.settle_dead_agent_run(TASK, "killed") == "failed"
        assert tracker.failed == [(TASK, "stale: 31m")]

    def test_an_answer_recorded_before_the_death_is_reported(
        self, outcome, monkeypatch
    ):
        tracker, webhooks = outcome
        _store_holds(monkeypatch, _DurableStore(), status="completed", answer="42")

        assert agent_run_death.settle_dead_agent_run(TASK, "killed") == "reported"

        [(_, result)] = tracker.completed
        assert result["answer"] == "42"
        assert [event for event, _ in webhooks.emitted] == ["agent.completed"]

    @pytest.mark.parametrize("ended", [TaskStatus.COMPLETED, TaskStatus.CANCELLED])
    def test_a_task_that_ended_is_left_alone(self, outcome, ended):
        tracker, webhooks = outcome
        tracker.set_status(TASK, ended)

        assert agent_run_death.settle_dead_agent_run(TASK, "killed") == "over"
        assert tracker.failed == [] and webhooks.emitted == []


class TestSettleDeadJob:
    @pytest.fixture
    def enqueued(self, monkeypatch):
        calls = []

        def get_queue(name):
            return SimpleNamespace(
                enqueue=lambda *args, **kwargs: calls.append((name, args, kwargs))
            )

        monkeypatch.setattr("baselith.core.task_queue.get_queue", get_queue)
        return calls

    @staticmethod
    def _job(func_name=AGENT_JOB):
        meta = {"tenant_id": "acme", "principal": {"scopes": []}, "llm_policy": "x"}
        return SimpleNamespace(id=TASK, func_name=func_name, origin="slow", meta=meta)

    @pytest.mark.parametrize(
        ("exc", "error"),
        [
            (JobKilledError("out of memory"), "out of memory"),
            (AbandonedJobError(), "The worker running the job died"),
        ],
    )
    def test_a_killed_agent_run_is_settled_as_its_tenant(self, enqueued, exc, error):
        settle_dead_job(self._job(), exc)

        [(queue, args, kwargs)] = enqueued
        assert queue == "slow"
        assert args[1:] == (TASK, error)
        assert kwargs["meta"] == {"tenant_id": "acme", "principal": {"scopes": []}}

    def test_a_job_that_raised_reported_itself(self, enqueued):
        settle_dead_job(self._job(), ValueError("nope"))
        assert enqueued == []

    def test_other_jobs_have_nothing_to_settle(self, enqueued):
        settle_dead_job(self._job("acme.jobs.other"), JobKilledError("x"))
        assert enqueued == []

    def test_the_registered_names_exist(self):
        for name, settler in job_death._SETTLED_BY.items():
            assert name == f"{agent_run.__name__}.{agent_run.run_agent_task.__name__}"
            assert settler.rpartition(".")[0] == agent_run_death.__name__
            assert callable(getattr(agent_run_death, settler.rpartition(".")[2]))
