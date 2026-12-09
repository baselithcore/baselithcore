"""A failure or a pause among overlapping durable branches.

The first failure cancels the siblings, durable or not. A branch that needs an
approval is not a failure: the branches already running finish the step they are
in (so it is recorded and replays on resume), none starts another node, none
queued begins, and the run is left awaiting that approval, not running.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from baselith.core.config.overrides import override_config
from baselith.core.orchestration.autonomy import ApprovalPendingError
from baselith.core.orchestration.checkpoint import (
    STATUS_AWAITING_APPROVAL,
    CheckpointManager,
    record_approval_decision,
)
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.workflows.builder import NodeType, WorkflowDefinition
from baselith.core.workflows.executor import ExecutionStatus, WorkflowExecutor
from tests.unit.core.workflows.parallel_support import (
    PARALLEL_ON,
    Probe,
    build_workflow,
    fanout,
    make_manager,
)

pytestmark = pytest.mark.unit


class TestFailureCancelsSiblings:
    @staticmethod
    def _tools() -> tuple[dict[str, Any], dict[str, list[str]]]:
        log: dict[str, list[str]] = {"cancelled": [], "finished": []}

        async def slow(value: Any = None) -> str:
            try:
                await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                log["cancelled"].append("slow")
                raise
            log["finished"].append("slow")
            return "ok"

        async def boom(value: Any = None) -> str:
            await asyncio.sleep(0.01)
            raise RuntimeError("boom")

        return {"slow": slow, "boom": boom}, log

    def _wf(self) -> WorkflowDefinition:
        wf = fanout(4)
        wf.get_node("t0").tool_id = "boom"
        return wf

    async def test_without_a_checkpoint(self) -> None:
        tools, log = self._tools()

        result = await WorkflowExecutor(tools=tools).execute(self._wf(), "x")

        assert result.status is ExecutionStatus.FAILED
        assert "boom" in (result.error or "")
        assert log["cancelled"] == ["slow"] * 3
        await asyncio.sleep(0.6)
        assert log["finished"] == []  # nothing ran on after the failure

    async def test_in_a_durable_run_with_overlap(self) -> None:
        tools, log = self._tools()
        manager = await make_manager(InMemoryCheckpointStore())

        with override_config(PARALLEL_ON):
            result = await WorkflowExecutor(tools=tools).execute(
                self._wf(), "x", checkpoint=manager
            )

        assert result.status is ExecutionStatus.FAILED
        assert log["cancelled"] == ["slow"] * 3
        await asyncio.sleep(0.6)
        assert log["finished"] == []


class TestApprovalPauseAmongSiblings:
    @staticmethod
    def _wf() -> WorkflowDefinition:
        return build_workflow(
            [
                [("t1", NodeType.TOOL, "slow")],
                [("t2", NodeType.TOOL, "slow")],
                [("gate", NodeType.HUMAN, None)],
            ]
        )

    async def test_siblings_in_flight_finish_and_the_run_waits_for_the_approval(
        self,
    ) -> None:
        probe = Probe(0.05)
        store = InMemoryCheckpointStore()
        manager = await make_manager(store)

        with override_config(PARALLEL_ON), pytest.raises(ApprovalPendingError):
            await WorkflowExecutor(tools={"slow": probe}).execute(
                self._wf(), "x", checkpoint=manager
            )

        stored = await store.load("r1")
        assert stored is not None
        # The tools that were running finished and were recorded...
        assert probe.calls == 2
        assert sum(1 for key in stored.steps if ":workflow:t" in key) == 2
        # ...and the run is listed as awaiting the approval, not as running.
        assert stored.status == STATUS_AWAITING_APPROVAL
        assert stored.pending_approval is not None

    async def test_after_the_approval_the_finished_siblings_replay(self) -> None:
        probe = Probe(0.02)
        store = InMemoryCheckpointStore()
        manager = await make_manager(store)
        with override_config(PARALLEL_ON), pytest.raises(ApprovalPendingError):
            await WorkflowExecutor(tools={"slow": probe}).execute(
                self._wf(), "x", checkpoint=manager
            )
        assert await record_approval_decision(store, "r1", True, approver="reviewer")

        loaded = await store.load("r1")
        assert loaded is not None
        resumed_probe = Probe(0.02)
        with override_config(PARALLEL_ON):
            result = await WorkflowExecutor(tools={"slow": resumed_probe}).execute(
                self._wf(), "x", checkpoint=CheckpointManager(store, loaded)
            )

        assert result.status is ExecutionStatus.COMPLETED, result.error
        assert resumed_probe.calls == 0  # both finished before the pause

    async def test_queued_branches_do_not_start_after_the_pause(self) -> None:
        # seven tools and the gate fill the eight slots; four more are queued
        tools: list[list[tuple[str, NodeType, str | None]]] = [
            [(f"t{i}", NodeType.TOOL, "slow")] for i in range(11)
        ]
        branches = [*tools[:7], [("gate", NodeType.HUMAN, None)], *tools[7:]]
        probe = Probe(0.05)
        manager = await make_manager(InMemoryCheckpointStore())

        with override_config(PARALLEL_ON), pytest.raises(ApprovalPendingError):
            await WorkflowExecutor(tools={"slow": probe}).execute(
                build_workflow(branches), "x", checkpoint=manager
            )

        assert probe.calls == 7  # the queue never began
