"""The recovery sweep ends the runs it re-enters instead of retrying them forever.

Two defects:

* a catalog workflow run (checkpoint intent ``workflow:<id>``, JSON input as
  ``query``) was re-entered through ``orchestrator.process``: no handler owns
  that intent, so the orchestrator answered an error without failing the
  checkpoint, the run stayed ``running`` and every later sweep did it again
  (its input travelling through the input guard and memory recall as a chat
  query). It now goes to the workflow runtime's own resume path;
* the same "error, checkpoint still ``running``" outcome for any intent with
  no handler left the run to be re-entered forever. It is now failed.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from baselith.core.config.workflows import WorkflowsConfig
from baselith.core.orchestration.checkpoint import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_NOT_STARTED,
    STATUS_RUNNING,
    ApprovalPrincipal,
    Checkpoint,
    InMemoryCheckpointStore,
    record_approval_decision,
)
from baselith.core.orchestration.checkpoint_history import fork_run
from baselith.core.orchestration.recovery import resume_interrupted_runs
from baselith.core.workflows.builder import WorkflowBuilder
from baselith.core.workflows.catalog import WorkflowCatalog
from baselith.core.workflows.executor import WorkflowExecutor
from baselith.core.workflows.runtime import AWAITING_APPROVAL, WorkflowRuntime
from baselith.core.workflows.service import set_workflow_service

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _no_workflow_service():
    set_workflow_service(None)
    yield
    set_workflow_service(None)


def _workflows_enabled(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    config = WorkflowsConfig(WORKFLOWS_ENABLED="true" if enabled else "false")
    monkeypatch.setattr(
        "baselith.core.config.workflows.get_workflows_config", lambda: config
    )


def _gated_runtime(
    store: InMemoryCheckpointStore, counter: dict[str, int]
) -> WorkflowRuntime:
    def act(value: Any) -> str:
        counter["n"] += 1
        return f"did:{value}"

    wf = (
        WorkflowBuilder("gated")
        .start()
        .tool("act", tool_id="act")
        .human("review")
        .template("done", "finished {{ output }}")
        .end()
        .build()
    )
    wf.id = "gated"
    catalog = WorkflowCatalog()
    catalog.register(wf)
    return WorkflowRuntime(
        catalog,
        config=WorkflowsConfig(WORKFLOWS_ENABLED="true"),
        executor_factory=lambda: WorkflowExecutor(tools={"act": act}),
        checkpoint_store=store,
    )


async def _crashed_workflow_run(
    store: InMemoryCheckpointStore, runtime: WorkflowRuntime
) -> str:
    """A gated run, approved, whose resuming worker then died mid-run."""
    paused = await runtime.run("gated", "job")
    assert paused.status == AWAITING_APPROVAL
    assert await record_approval_decision(
        store,
        paused.run_id,
        True,
        approver=ApprovalPrincipal(id="alice", auth_method="test"),
    )
    checkpoint = await store.load(paused.run_id)
    assert checkpoint is not None
    checkpoint.status = STATUS_RUNNING
    await store.save(checkpoint)
    return paused.run_id


def _orchestrator() -> Any:
    orchestrator = SimpleNamespace()
    orchestrator.process = AsyncMock(return_value={"response": "ok"})
    return orchestrator


class TestWorkflowRuns:
    async def test_a_crashed_workflow_run_resumes_through_the_workflow_runtime(
        self,
    ) -> None:
        store = InMemoryCheckpointStore()
        counter = {"n": 0}
        runtime = _gated_runtime(store, counter)
        run_id = await _crashed_workflow_run(store, runtime)
        set_workflow_service(SimpleNamespace(runtime=runtime))
        orchestrator = _orchestrator()

        report = await resume_interrupted_runs(orchestrator, store)

        assert report.resumed == [run_id]
        orchestrator.process.assert_not_awaited()
        checkpoint = await store.load(run_id)
        assert checkpoint is not None and checkpoint.status == STATUS_COMPLETED
        assert checkpoint.answer == "finished did:job"
        assert counter["n"] == 1, "the finished node replays, it does not run again"

    async def test_a_fork_of_a_workflow_run_waits_for_the_workflow_resume(
        self,
    ) -> None:
        store = InMemoryCheckpointStore(history_enabled=True)
        counter = {"n": 0}
        runtime = _gated_runtime(store, counter)
        source = (await runtime.run("gated", "job")).run_id
        fork = await fork_run(store, source, 1, "fork")
        assert fork is not None and counter["n"] == 1
        set_workflow_service(SimpleNamespace(runtime=runtime))

        report = await resume_interrupted_runs(_orchestrator(), store)

        assert report.resumed == [] and counter["n"] == 1
        assert (await store.load("fork")).status == STATUS_NOT_STARTED

        assert (await runtime.resume("fork")).status == AWAITING_APPROVAL
        assert counter["n"] == 2

    async def test_without_a_workflow_runtime_the_run_is_failed_with_the_reason(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _workflows_enabled(monkeypatch, False)
        store = InMemoryCheckpointStore()
        await store.save(
            Checkpoint(run_id="wf", query='"job"', intent="workflow:gated")
        )
        orchestrator = _orchestrator()

        report = await resume_interrupted_runs(orchestrator, store)

        orchestrator.process.assert_not_awaited()
        assert "WORKFLOWS_ENABLED" in report.failed["wf"]
        checkpoint = await store.load("wf")
        assert checkpoint is not None and checkpoint.status == STATUS_FAILED
        assert "WORKFLOWS_ENABLED" in (checkpoint.error or "")
        # Failed runs leave the resumable set: the next sweep does not see it.
        assert await store.list_resumable() == []

    async def test_a_runtime_not_started_yet_leaves_the_run_for_the_next_sweep(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _workflows_enabled(monkeypatch, True)
        store = InMemoryCheckpointStore()
        await store.save(
            Checkpoint(run_id="wf", query='"job"', intent="workflow:gated")
        )
        orchestrator = _orchestrator()

        report = await resume_interrupted_runs(orchestrator, store)

        orchestrator.process.assert_not_awaited()
        assert report.skipped == ["wf"] and not report.failed
        checkpoint = await store.load("wf")
        assert checkpoint is not None and checkpoint.status == STATUS_RUNNING

    async def test_a_workflow_that_left_the_catalog_fails_its_run(self) -> None:
        store = InMemoryCheckpointStore()
        runtime = _gated_runtime(store, {"n": 0})
        run_id = await _crashed_workflow_run(store, runtime)
        runtime.catalog.remove("gated")
        set_workflow_service(SimpleNamespace(runtime=runtime))

        report = await resume_interrupted_runs(_orchestrator(), store)

        assert "no longer in the catalog" in report.failed[run_id]
        checkpoint = await store.load(run_id)
        assert checkpoint is not None and checkpoint.status == STATUS_FAILED

    async def test_a_busy_runtime_skips_the_run(self) -> None:
        from baselith.core.workflows.runtime import RuntimeBusyError

        store = InMemoryCheckpointStore()
        await store.save(
            Checkpoint(run_id="wf", query='"job"', intent="workflow:gated")
        )
        runtime = SimpleNamespace(resume=AsyncMock(side_effect=RuntimeBusyError()))
        set_workflow_service(SimpleNamespace(runtime=runtime))

        report = await resume_interrupted_runs(_orchestrator(), store)

        assert report.skipped == ["wf"]
        checkpoint = await store.load("wf")
        assert checkpoint is not None and checkpoint.status == STATUS_RUNNING


class TestNoHandlerOnResume:
    async def test_a_run_whose_intent_has_no_handler_is_failed_once(self) -> None:
        from baselith.core.orchestration.orchestrator import Orchestrator

        store = InMemoryCheckpointStore()
        await store.save(
            Checkpoint(run_id="r1", query="carry on", intent="retired_intent")
        )
        orchestrator = Orchestrator(checkpoint_store=store, default_intent="x")

        report = await resume_interrupted_runs(orchestrator, store)

        assert "No handler available" in report.failed["r1"]
        checkpoint = await store.load("r1")
        assert checkpoint is not None and checkpoint.status == STATUS_FAILED
        assert "retired_intent" in (checkpoint.error or "")
        second = await resume_interrupted_runs(orchestrator, store)
        assert second.resumed == [] and second.failed == {}

    async def test_an_error_result_on_an_already_ended_run_is_left_alone(
        self,
    ) -> None:
        store = InMemoryCheckpointStore()
        await store.save(Checkpoint(run_id="r1", query="q", intent="i"))

        async def _process(*_: Any, **__: Any) -> dict[str, Any]:
            # A handler error: the orchestrator already failed the checkpoint.
            checkpoint = await store.load("r1")
            assert checkpoint is not None
            checkpoint.status = STATUS_FAILED
            checkpoint.error = "handler exploded"
            await store.save(checkpoint)
            return {"response": "handler exploded", "error": True}

        orchestrator = SimpleNamespace(process=AsyncMock(side_effect=_process))

        report = await resume_interrupted_runs(orchestrator, store)

        assert report.failed == {"r1": "handler exploded"}
        checkpoint = await store.load("r1")
        assert checkpoint is not None and checkpoint.error == "handler exploded"

    async def test_a_queued_job_learns_its_run_failed(self) -> None:
        from baselith.core.orchestration.run_completion import (
            COMPLETION_NOTIFY_KEY,
            register_completion_notifier,
        )

        seen: list[dict[str, Any]] = []

        async def _notify(spec: dict[str, Any], result: dict[str, Any]) -> None:
            seen.append(result)

        register_completion_notifier("test.recovery_no_handler", _notify)
        store = InMemoryCheckpointStore()
        await store.save(
            Checkpoint(
                run_id="r1",
                query="q",
                intent="gone",
                inputs={COMPLETION_NOTIFY_KEY: {"kind": "test.recovery_no_handler"}},
            )
        )
        orchestrator = SimpleNamespace(
            process=AsyncMock(
                return_value={"response": "No handler available", "error": True}
            )
        )

        report = await resume_interrupted_runs(orchestrator, store)

        assert "r1" in report.failed
        assert seen and seen[0]["error"] is True
