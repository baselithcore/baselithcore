"""ITERATION items of a durable run overlap when ``ORCHESTRATOR_DURABLE_PARALLEL`` is on.

A durable ITERATION ran its items one at a time whatever ``concurrency`` it
declared. With the setting on it honours the declared concurrency; each item
keeps its own child scope of the node visit, so replay is unchanged.
"""

from __future__ import annotations

import asyncio
import itertools
from typing import Any

import pytest

from baselith.core.config.orchestration import OrchestrationConfig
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

pytestmark = pytest.mark.unit

#: The in-process ledger: this is built before the suite pins it in the environment.
PARALLEL_ON = OrchestrationConfig(durable_parallel=True, tool_ledger="memory")


def _chain(*nodes: WorkflowNode) -> WorkflowDefinition:
    wf = WorkflowDefinition(id="it-wf", name="t")
    ordered = [
        WorkflowNode(id="start", type=NodeType.START, label="s"),
        *nodes,
        WorkflowNode(id="end", type=NodeType.END, label="e"),
    ]
    for node in ordered:
        wf.add_node(node)
    for i, (a, b) in enumerate(itertools.pairwise(ordered)):
        wf.add_edge(WorkflowEdge(id=f"e{i}", source_id=a.id, target_id=b.id))
    return wf


def _sub() -> WorkflowDefinition:
    sub = WorkflowDefinition(id="sub", name="sub")
    for node_id, node_type, tool in (
        ("s", NodeType.START, None),
        ("t", NodeType.TOOL, "work"),
        ("e", NodeType.END, None),
    ):
        sub.add_node(
            WorkflowNode(id=node_id, type=node_type, label=node_id, tool_id=tool)
        )
    sub.add_edge(WorkflowEdge(id="a", source_id="s", target_id="t"))
    sub.add_edge(WorkflowEdge(id="b", source_id="t", target_id="e"))
    return sub


def _iteration(**config: Any) -> WorkflowDefinition:
    return _chain(
        WorkflowNode(
            id="it",
            type=NodeType.ITERATION,
            label="it",
            config={"workflow": _sub(), "items": "{{ input }}", **config},
        )
    )


class _Work:
    def __init__(self, delay: float = 0.03) -> None:
        self.delay = delay
        self.calls = 0
        self.running = 0
        self.peak = 0

    async def __call__(self, value: Any) -> Any:
        self.calls += 1
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.running -= 1
        return value * 2


async def _durable(
    work: _Work, wf: WorkflowDefinition, items: list[int], *, parallel: bool
) -> tuple[Any, InMemoryCheckpointStore]:
    store = InMemoryCheckpointStore()
    checkpoint = Checkpoint(run_id="r1", query="q")
    await store.save(checkpoint)
    manager = CheckpointManager(store, checkpoint)
    executor = WorkflowExecutor(tools={"work": work})
    if parallel:
        with override_config(PARALLEL_ON):
            return await executor.execute(wf, items, checkpoint=manager), store
    return await executor.execute(wf, items, checkpoint=manager), store


async def test_the_declared_concurrency_applies_with_the_setting_on() -> None:
    work = _Work()
    result, _ = await _durable(
        work, _iteration(concurrency=4), list(range(8)), parallel=True
    )

    assert result.status is ExecutionStatus.COMPLETED, result.error
    assert result.output == [i * 2 for i in range(8)]  # item order kept
    assert work.peak == 4


async def test_by_default_a_durable_iteration_stays_one_item_at_a_time() -> None:
    work = _Work(0.005)
    result, _ = await _durable(
        work, _iteration(concurrency=4), list(range(5)), parallel=False
    )

    assert result.output == [i * 2 for i in range(5)]
    assert work.peak == 1


async def test_a_concurrently_run_iteration_replays_without_executing() -> None:
    work = _Work(0.005)
    wf = _iteration(concurrency=4)  # one definition: the pin is a fingerprint of it
    result, store = await _durable(work, wf, list(range(6)), parallel=True)
    loaded = await store.load("r1")
    assert loaded is not None

    again_work = _Work(0.005)
    with override_config(PARALLEL_ON):
        again = await WorkflowExecutor(tools={"work": again_work}).execute(
            wf, list(range(6)), checkpoint=CheckpointManager(store, loaded)
        )

    assert again.output == result.output
    assert again_work.calls == 0


async def test_a_failing_item_cancels_the_items_in_flight() -> None:
    log: list[str] = []

    async def work(value: int) -> int:
        if value == 0:
            await asyncio.sleep(0.01)
            raise ValueError("first fails")
        try:
            await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            log.append("cancelled")
            raise
        log.append("finished")
        return value

    store = InMemoryCheckpointStore()
    checkpoint = Checkpoint(run_id="r1", query="q")
    await store.save(checkpoint)
    with override_config(PARALLEL_ON):
        result = await WorkflowExecutor(tools={"work": work}).execute(
            _iteration(concurrency=3),
            [0, 1, 2],
            checkpoint=CheckpointManager(store, checkpoint),
        )

    assert result.status is ExecutionStatus.FAILED
    assert log == ["cancelled", "cancelled"]
