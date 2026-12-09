"""Fan-out of a PARALLEL node: run its branches, return where they converge.

Split from :mod:`baselith.core.workflows.executor` (module size cap).

Three ways a fan-out runs, chosen per PARALLEL visit:

* **Not durable** — the branches overlap. The first branch that fails cancels
  the others and the call waits for them to stop before it raises: a failed
  run does not leave siblings calling tools after it was reported failed.
* **Durable, default** — the branches run one after the other, in edge order,
  exactly as before.
* **Durable, ``ORCHESTRATOR_DURABLE_PARALLEL=true``** — the branches overlap
  (at most :data:`~baselith.core.workflows.branch.MAX_PARALLEL_BRANCHES` at
  once) when they provably visit disjoint nodes
  (:func:`~baselith.core.workflows.branch.branches_are_disjoint`); otherwise,
  or when the run holds a pre-content-addressed step, in sequence. The store
  serialises every step save under one lock, steps are keyed by node and
  occurrence rather than by when they ran, and a branch that needs an approval
  lets the others finish their step before the run pauses
  (:func:`~baselith.core.orchestration.durable_fanout.run_durable_fanout`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING, Any

from baselith.core.utils.fanout import Halt, run_fanout

from .branch import (
    MAX_PARALLEL_BRANCHES,
    branches_are_disjoint,
    enter_branch,
)

if TYPE_CHECKING:
    from .builder import WorkflowDefinition, WorkflowEdge, WorkflowNode
    from .executor import ExecutionContext, WorkflowExecutor

__all__ = ["execute_parallel"]


async def execute_parallel(
    executor: WorkflowExecutor,
    workflow: WorkflowDefinition,
    edges: list[WorkflowEdge],
    context: ExecutionContext,
    halt: Halt | None = None,
) -> WorkflowNode | None:
    """Execute branches; return their convergence MERGE node.

    Each branch halts before a MERGE node. All branches must converge on the
    same one (or on none — legacy graphs whose branches run to END); divergent
    merges are a graph error. The returned node is executed by the caller
    exactly once, after every branch has completed.

    Args:
        executor: The executor running the workflow.
        workflow: The definition.
        edges: The PARALLEL node's outgoing edges, one per branch.
        context: The run's execution context.
        halt: The enclosing fan-out's flag when this one is nested in a branch.

    Returns:
        The MERGE node the branches converge on, or ``None``.

    Raises:
        RuntimeError: The branches converge on different MERGE nodes.
    """
    starts = [n for n in (workflow.get_node(e.target_id) for e in edges) if n]
    if not starts:
        return None

    def run_branch(
        node: WorkflowNode, branch_halt: Halt | None
    ) -> Awaitable[WorkflowNode | None]:
        return executor._run_chain(
            workflow, node, context, halt_before_merge=True, halt=branch_halt
        )

    checkpoint = context.__dict__.get("_checkpoint")
    halted: list[WorkflowNode | None]
    if checkpoint is None:
        halted = await run_fanout(
            [partial(run_branch, node) for node in starts], parent=halt
        )
    elif _overlaps(checkpoint, workflow, starts):
        from baselith.core.orchestration.durable_fanout import run_durable_fanout

        seed = context.get_last_output()  # what every branch starts from

        def overlapping(node: WorkflowNode) -> Callable[[Halt], Awaitable[Any]]:
            async def branch(branch_halt: Halt) -> WorkflowNode | None:
                enter_branch(seed)
                return await run_branch(node, branch_halt)

            return branch

        halted = await run_durable_fanout(
            checkpoint,
            [overlapping(node) for node in starts],
            limit=MAX_PARALLEL_BRANCHES,
            parent=halt,
        )
    else:
        # Sequential (edge order): replay cursors assign the same key to the
        # same node on every pass.
        halted = [await run_branch(node, halt) for node in starts]
    merges = {n.id: n for n in halted if n is not None}
    if len(merges) > 1:
        raise RuntimeError(
            f"Parallel branches converge on different MERGE nodes: {sorted(merges)}"
        )
    return next(iter(merges.values()), None)


def _overlaps(
    checkpoint: Any, workflow: WorkflowDefinition, starts: list[WorkflowNode]
) -> bool:
    """Whether this durable fan-out may run its branches at the same time."""
    if len(starts) < 2:
        return False
    from baselith.core.orchestration.durable_fanout import concurrent_steps_allowed

    return concurrent_steps_allowed(checkpoint) and branches_are_disjoint(
        workflow, starts
    )
