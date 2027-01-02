"""Recovery leaves alone the runs the orchestrator did not start.

A feature that keeps its own work in the checkpoint store writes a checkpoint with
neither an intent nor inputs, and goes on by itself. Re-entered as a chat run, its
label was answered as a question and the run was closed with that answer.
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock

import pytest

from baselith.core.orchestration.checkpoint import (
    STATUS_RUNNING,
    Checkpoint,
    CheckpointStore,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_init import init_checkpoint
from baselith.core.orchestration.checkpoint_projection import (
    state_from_checkpoint,
    state_from_row,
)
from baselith.core.orchestration.recovery import resume_interrupted_runs
from baselith.core.orchestration.recovery_resume import resume_one

pytestmark = [pytest.mark.unit]


def _orchestrator() -> Any:
    return AsyncMock(process=AsyncMock(return_value={"response": "an answer"}))


async def _store(*runs: Checkpoint) -> CheckpointStore:
    store = InMemoryCheckpointStore()
    for run in runs:
        await store.save(run)
    return store


async def test_a_run_of_another_feature_is_not_answered_as_a_chat() -> None:
    store = await _store(Checkpoint(run_id="pipeline", query="Subject of a post"))
    before = await store.load("pipeline")
    orchestrator = _orchestrator()

    report = await resume_interrupted_runs(orchestrator, store)

    assert report.skipped == ["pipeline"] and not report.resumed
    orchestrator.process.assert_not_awaited()
    after = await store.load("pipeline")
    assert after is not None and before is not None
    assert after.to_dict() == before.to_dict()


async def test_it_takes_no_place_from_the_runs_to_resume() -> None:
    foreign = [Checkpoint(run_id=f"pipeline-{i}", query="x") for i in range(5)]
    store = await _store(Checkpoint(run_id="chat", query="q", intent="qa"), *foreign)

    report = await resume_interrupted_runs(_orchestrator(), store, max_runs=1)

    assert report.resumed == ["chat"]


async def test_it_is_judged_again_on_the_run_itself() -> None:
    store = await _store(Checkpoint(run_id="pipeline", query="x"))
    orchestrator = _orchestrator()

    assert await resume_one(orchestrator, store, "pipeline") == ("skipped", None)
    orchestrator.process.assert_not_awaited()


async def test_a_run_interrupted_before_its_intent_was_known_is_resumed() -> None:
    store = InMemoryCheckpointStore()
    manager = await init_checkpoint(store, "q", {}, None, None, "early", False)
    opened = manager.checkpoint
    assert opened.intent is None and opened.status == STATUS_RUNNING
    store._store["early"]["lease_expires_at"] = time.time() - 60

    report = await resume_interrupted_runs(_orchestrator(), store)

    assert report.resumed == ["early"]


@pytest.mark.parametrize(
    ("fields", "orchestrated"),
    [({}, False), ({"intent": "qa"}, True), ({"inputs": {"strategy": "react"}}, True)],
)
def test_what_tells_them_apart(fields: dict[str, Any], orchestrated: bool) -> None:
    state = state_from_checkpoint(Checkpoint(run_id="r", **fields))
    assert state.orchestrated is orchestrated


def test_a_projection_without_the_column_keeps_the_run() -> None:
    assert state_from_row({"run_id": "r", "status": "running"}).orchestrated
