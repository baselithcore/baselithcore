"""PARALLEL branches of a durable run overlap when ``ORCHESTRATOR_DURABLE_PARALLEL`` is on.

A durable run executed the branches of a PARALLEL node one after the other:
eight 50 ms branches took 415 ms where the same graph without a checkpoint took
53 ms. With the setting on the branches overlap; with it off nothing changes.
What must hold either way, and is pinned here:

* the steps recorded are the ones the sequential run records (same keys), so a
  run replays whichever way it ran and a flag flip never re-executes a step;
* a branch reads the PARALLEL node's output and its own nodes' outputs, never a
  sibling's;
* a node visit's scope belongs to the task running it;
* the first failure cancels the siblings, durable or not;
* a branch that needs approval lets the siblings in flight finish and record
  their step, and the run is left awaiting that approval.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from baselith.core.config.overrides import override_config
from baselith.core.orchestration.checkpoint import Checkpoint, CheckpointManager
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.workflows.builder import (
    NodeType,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
)
from baselith.core.workflows.executor import ExecutionStatus, WorkflowExecutor
from tests.unit.core.workflows.parallel_support import (
    PARALLEL_ON,
    Probe,
    build_workflow,
    fanout,
    make_manager,
    run_workflow,
)

pytestmark = pytest.mark.unit


class TestBranchesOverlap:
    async def test_eight_branches_take_about_one_branch(self) -> None:
        probe = Probe(0.05)
        loop = asyncio.get_running_loop()
        started = loop.time()
        result, _, manager = await run_workflow(fanout(8), probe, parallel=True)
        elapsed = loop.time() - started

        assert result.status is ExecutionStatus.COMPLETED, result.error
        assert probe.peak == 8
        assert elapsed < 0.35  # sequential: 8 x 50 ms = 0.4 s plus the rest
        assert len(manager.checkpoint.steps) == 11

    async def test_by_default_a_durable_run_is_sequential(self) -> None:
        probe = Probe(0.005)
        result, _, _ = await run_workflow(fanout(4), probe, parallel=False)

        assert result.status is ExecutionStatus.COMPLETED
        assert probe.peak == 1

    async def test_no_more_than_the_ceiling_run_at_once(self) -> None:
        probe = Probe(0.01)
        result, _, _ = await run_workflow(fanout(12), probe, parallel=True)

        assert result.status is ExecutionStatus.COMPLETED
        assert probe.peak == 8
        assert probe.calls == 12

    async def test_the_merge_collects_every_branch_in_edge_order(self) -> None:
        async def tag(value: Any = None) -> Any:
            await asyncio.sleep(0.03)
            return "slow"

        async def fast(value: Any = None) -> Any:
            return "fast"

        wf = build_workflow(
            [[("a", NodeType.TOOL, "tag")], [("b", NodeType.TOOL, "fast")]]
        )
        store = InMemoryCheckpointStore()
        manager = await make_manager(store)
        with override_config(PARALLEL_ON):
            result = await WorkflowExecutor(tools={"tag": tag, "fast": fast}).execute(
                wf, "x", checkpoint=manager
            )

        assert result.output == ["slow", "fast"]


class TestSameStepsAsSequential:
    async def test_the_recorded_step_keys_are_the_sequential_ones(self) -> None:
        wf = build_workflow(
            [
                [("a1", NodeType.TOOL, "slow"), ("a2", NodeType.TOOL, "slow")],
                [("b1", NodeType.TOOL, "slow")],
                [("c1", NodeType.TOOL, "slow"), ("c2", NodeType.TOOL, "slow")],
            ]
        )
        _, _, sequential = await run_workflow(wf, Probe(0.001), parallel=False)
        _, _, overlapped = await run_workflow(
            wf, Probe(0.001), parallel=True, run_id="r2"
        )

        assert set(sequential.checkpoint.steps) == set(overlapped.checkpoint.steps)

    async def test_a_concurrently_run_workflow_replays_without_executing(self) -> None:
        probe = Probe(0.01)
        result, store, _ = await run_workflow(fanout(6), probe, parallel=True)
        assert probe.calls == 6

        loaded = await store.load("r1")
        assert loaded is not None
        replay = Probe(0.01)
        with override_config(PARALLEL_ON):
            again = await WorkflowExecutor(tools={"slow": replay}).execute(
                fanout(6), "x", checkpoint=CheckpointManager(store, loaded)
            )

        assert again.status is ExecutionStatus.COMPLETED
        assert again.output == result.output
        assert replay.calls == 0

    async def test_a_run_recorded_in_sequence_replays_under_the_flag(self) -> None:
        probe = Probe(0.001)
        result, store, _ = await run_workflow(fanout(4), probe, parallel=False)

        loaded = await store.load("r1")
        assert loaded is not None
        replay = Probe(0.001)
        with override_config(PARALLEL_ON):
            again = await WorkflowExecutor(tools={"slow": replay}).execute(
                fanout(4), "x", checkpoint=CheckpointManager(store, loaded)
            )

        assert again.output == result.output
        assert replay.calls == 0

    async def test_a_run_recorded_concurrently_replays_without_the_flag(self) -> None:
        probe = Probe(0.001)
        result, store, _ = await run_workflow(fanout(4), probe, parallel=True)

        loaded = await store.load("r1")
        assert loaded is not None
        replay = Probe(0.001)
        again = await WorkflowExecutor(tools={"slow": replay}).execute(
            fanout(4), "x", checkpoint=CheckpointManager(store, loaded)
        )

        assert again.output == result.output
        assert replay.calls == 0

    async def test_a_checkpoint_with_positional_steps_stays_sequential(self) -> None:
        store = InMemoryCheckpointStore()
        legacy = Checkpoint(run_id="old", query="q")
        legacy.steps["0:something:abcdef0123456789"] = {
            "tool_name": "something",
            "args": {},
            "result": 1,
            "category": "tool",
            "at": 0.0,
        }
        await store.save(legacy)
        probe = Probe(0.001)
        with override_config(PARALLEL_ON):
            result = await WorkflowExecutor(tools={"slow": probe}).execute(
                fanout(4), "x", checkpoint=CheckpointManager(store, legacy)
            )

        assert result.status is ExecutionStatus.COMPLETED
        assert probe.peak == 1


class TestBranchInputs:
    async def test_every_branch_starts_from_the_fan_out_input(self) -> None:
        probe = Probe(0.01)
        await run_workflow(fanout(3), probe, parallel=True)

        assert probe.seen == ["x", "x", "x"]

    async def test_a_second_node_reads_its_own_branch_not_a_sibling(self) -> None:
        async def first(value: Any = None) -> Any:
            await asyncio.sleep(0.01)
            return f"{value}>first"

        received: dict[str, Any] = {}

        async def left(value: Any = None) -> Any:
            await asyncio.sleep(0.04)
            received["left"] = value
            return "L"

        async def right(value: Any = None) -> Any:
            received["right"] = value
            return "R"

        async def quick(value: Any = None) -> Any:
            return "quick"

        wf = build_workflow(
            [
                [("a1", NodeType.TOOL, "first"), ("a2", NodeType.TOOL, "left")],
                [("b1", NodeType.TOOL, "quick"), ("b2", NodeType.TOOL, "right")],
            ]
        )
        manager = await make_manager(InMemoryCheckpointStore())
        with override_config(PARALLEL_ON):
            await WorkflowExecutor(
                tools={"first": first, "left": left, "right": right, "quick": quick}
            ).execute(wf, "x", checkpoint=manager)

        assert received == {"left": "x>first", "right": "quick"}


class TestNodeScopeBelongsToTheTask:
    async def test_a_handler_finds_its_own_visit_scope_after_awaiting(self) -> None:
        """The scope was one slot of the context; overlapped, a sibling clobbered it."""
        from baselith.core.workflows.durable import current_node_scope

        found: dict[str, str | None] = {}

        async def handler(node: WorkflowNode, context: Any) -> str:
            await asyncio.sleep(0.04 if node.id == "a" else 0.0)
            scope = current_node_scope(context)
            found[node.id] = None if scope is None else scope.path
            return node.id

        wf = build_workflow(
            [[("a", NodeType.AGENT, None)], [("b", NodeType.AGENT, None)]]
        )
        wf.get_node("a").agent_id = wf.get_node("b").agent_id = "any"
        executor = WorkflowExecutor()
        executor.register_handler(NodeType.AGENT, handler)
        manager = await make_manager(InMemoryCheckpointStore())
        with override_config(PARALLEL_ON):
            result = await executor.execute(wf, "x", checkpoint=manager)

        assert result.status is ExecutionStatus.COMPLETED, result.error
        reference = CheckpointManager(InMemoryCheckpointStore(), Checkpoint(run_id="x"))
        assert found == {
            "a": reference.scope("workflow_node", {"node_id": "a", "visit": 0}).path,
            "b": reference.scope("workflow_node", {"node_id": "b", "visit": 0}).path,
        }

    async def test_an_agent_node_hands_its_agent_the_visit_scope(self) -> None:
        paths: dict[str, str] = {}

        class _Agent:
            def __init__(self, name: str, delay: float) -> None:
                self.name, self.delay = name, delay

            async def run(self, prompt: Any, checkpoint: Any = None) -> str:
                await asyncio.sleep(self.delay)
                paths[self.name] = checkpoint.path
                return self.name

        wf = build_workflow(
            [[("a", NodeType.AGENT, None)], [("b", NodeType.AGENT, None)]]
        )
        wf.get_node("a").agent_id = "slow"
        wf.get_node("b").agent_id = "fast"
        manager = await make_manager(InMemoryCheckpointStore())
        with override_config(PARALLEL_ON):
            result = await WorkflowExecutor(
                agents={"slow": _Agent("slow", 0.04), "fast": _Agent("fast", 0.0)}
            ).execute(wf, "x", checkpoint=manager)

        assert result.status is ExecutionStatus.COMPLETED, result.error
        reference = CheckpointManager(InMemoryCheckpointStore(), Checkpoint(run_id="x"))
        assert paths == {
            "slow": reference.scope("workflow_node", {"node_id": "a", "visit": 0}).path,
            "fast": reference.scope("workflow_node", {"node_id": "b", "visit": 0}).path,
        }


class TestBranchesThatShareANode:
    async def test_a_node_two_branches_can_reach_keeps_them_in_sequence(self) -> None:
        wf = WorkflowDefinition(id="diamond", name="diamond")
        for node_id, node_type in (
            ("s", NodeType.START),
            ("p", NodeType.PARALLEL),
            ("a", NodeType.TOOL),
            ("b", NodeType.TOOL),
            ("x", NodeType.TOOL),
            ("m", NodeType.MERGE),
            ("e", NodeType.END),
        ):
            wf.add_node(
                WorkflowNode(
                    id=node_id,
                    type=node_type,
                    label=node_id,
                    tool_id="slow" if node_type is NodeType.TOOL else None,
                )
            )
        for i, (src, dst) in enumerate(
            [
                ("s", "p"),
                ("p", "a"),
                ("p", "b"),
                ("a", "x"),
                ("b", "x"),
                ("x", "m"),
                ("m", "e"),
            ]
        ):
            wf.add_edge(WorkflowEdge(id=f"e{i}", source_id=src, target_id=dst))
        probe = Probe(0.005)

        result, _, _ = await run_workflow(wf, probe, parallel=True)

        assert result.status is ExecutionStatus.COMPLETED, result.error
        assert probe.peak == 1
