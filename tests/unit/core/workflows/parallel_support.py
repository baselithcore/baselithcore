"""Shared building blocks of the durable-parallel workflow tests."""

from __future__ import annotations

import asyncio
from typing import Any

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
from baselith.core.workflows.executor import WorkflowExecutor

#: The in-process ledger: this is built before the suite pins it in the environment.
PARALLEL_ON = OrchestrationConfig(durable_parallel=True, tool_ledger="memory")


def build_workflow(
    branches: list[list[tuple[str, NodeType, str | None]]], wid: str = "w"
) -> WorkflowDefinition:
    """``START -> PARALLEL -> (branch chains) -> MERGE -> END``."""
    wf = WorkflowDefinition(id=wid, name=wid)
    for node_id, node_type in (
        ("s", NodeType.START),
        ("p", NodeType.PARALLEL),
        ("m", NodeType.MERGE),
        ("e", NodeType.END),
    ):
        wf.add_node(WorkflowNode(id=node_id, type=node_type, label=node_id))
    wf.add_edge(WorkflowEdge(id="e0", source_id="s", target_id="p"))
    for b, chain in enumerate(branches):
        previous = "p"
        for node_id, node_type, tool in chain:
            wf.add_node(
                WorkflowNode(id=node_id, type=node_type, label=node_id, tool_id=tool)
            )
            wf.add_edge(
                WorkflowEdge(
                    id=f"{previous}>{node_id}", source_id=previous, target_id=node_id
                )
            )
            previous = node_id
        wf.add_edge(WorkflowEdge(id=f"b{b}", source_id=previous, target_id="m"))
    wf.add_edge(WorkflowEdge(id="z", source_id="m", target_id="e"))
    return wf


def fanout(n: int, tool: str = "slow") -> WorkflowDefinition:
    return build_workflow([[(f"t{i}", NodeType.TOOL, tool)] for i in range(n)])


class Probe:
    """A tool that counts calls and how many ran at once."""

    def __init__(self, delay: float = 0.05) -> None:
        self.delay = delay
        self.calls = 0
        self.running = 0
        self.peak = 0
        self.seen: list[Any] = []

    async def __call__(self, value: Any = None) -> Any:
        self.calls += 1
        self.seen.append(value)
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.running -= 1
        return f"ok{self.calls}"


async def make_manager(
    store: InMemoryCheckpointStore, run_id: str = "r1"
) -> CheckpointManager:
    checkpoint = Checkpoint(run_id=run_id, query="q")
    await store.save(checkpoint)
    return CheckpointManager(store, checkpoint)


async def run_workflow(
    workflow: WorkflowDefinition,
    probe: Probe,
    *,
    parallel: bool,
    store: InMemoryCheckpointStore | None = None,
    run_id: str = "r1",
) -> tuple[Any, InMemoryCheckpointStore, CheckpointManager]:
    store = store or InMemoryCheckpointStore()
    manager = await make_manager(store, run_id)
    executor = WorkflowExecutor(tools={"slow": probe})
    if parallel:
        with override_config(PARALLEL_ON):
            result = await executor.execute(workflow, "x", checkpoint=manager)
    else:
        result = await executor.execute(workflow, "x", checkpoint=manager)
    return result, store, manager
