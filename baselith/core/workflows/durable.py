"""Durable node visits for the workflow executor.

Split from :mod:`baselith.core.workflows.executor` (module size cap). A node
visit under a checkpoint is one recorded step — a resumed run replays the
node's output without re-executing it — and the work inside the visit gets its
own child scope of the run's checkpoint (see
:mod:`baselith.core.orchestration.checkpoint_scope`). AGENT nodes hand that
scope to the agent, crew or colony they run, so a node interrupted half-way
resumes from its own recorded calls instead of from scratch.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from .branch import in_branch

if TYPE_CHECKING:
    from .builder import WorkflowNode
    from .executor import ExecutionContext, NodeHandler, WorkflowExecutor

__all__ = ["NODE_CHECKPOINT_KEY", "current_node_scope", "run_durable_node"]

#: ``ExecutionContext.__dict__`` key holding the running visit's scope.
NODE_CHECKPOINT_KEY = "_node_checkpoint"

#: ``(context, scope)`` of the node visit the running task is in. The context
#: slot above is one value for the whole run, which is right while one node
#: runs at a time and wrong the moment two branches overlap, so the handlers
#: read this first. It names the context it was set for: a workflow run nested
#: inside the visit (an agent that runs its own) has another context and must
#: not find this visit's scope.
_NODE_SCOPE: ContextVar[tuple[Any, Any] | None] = ContextVar(
    "workflow_node_scope", default=None
)


def current_node_scope(context: ExecutionContext) -> Any | None:
    """The scope of the node visit the calling task is running, if any."""
    held = _NODE_SCOPE.get()
    if held is not None and held[0] is context:
        return held[1]
    return context.__dict__.get(NODE_CHECKPOINT_KEY)


async def run_durable_node(
    executor: WorkflowExecutor,
    checkpoint: Any,
    handler: NodeHandler,
    node: WorkflowNode,
    context: ExecutionContext,
) -> Any:
    """Run one node visit (all its attempts) as a checkpoint step.

    One step per visit: the n-th visit of a node is its n-th occurrence,
    however many retries the run needed. The visit's scope is exposed as
    :func:`current_node_scope` (and, outside a concurrent branch, in
    ``context.__dict__[NODE_CHECKPOINT_KEY]``) and bound as the ambient
    checkpoint while the handler runs. Overlapping branches each have their
    own task, so the scope is per task and the shared slot is left unwritten.
    """
    from baselith.core.orchestration.checkpoint_scope import bind_checkpoint

    name = f"workflow:{node.id}"
    args = {"node_id": node.id, "node_type": node.type.value}
    occurrence = checkpoint.next_occurrence(name, args)
    make_scope = getattr(checkpoint, "scope", None)
    node_scope = (
        make_scope("workflow_node", {"node_id": node.id, "visit": occurrence})
        if make_scope is not None
        else None
    )

    async def _attempts() -> Any:
        token = _NODE_SCOPE.set((context, node_scope))
        shared_slot = not in_branch()
        if shared_slot:
            context.__dict__[NODE_CHECKPOINT_KEY] = node_scope
        try:
            with bind_checkpoint(node_scope):
                return await executor._run_node_attempts(handler, node, context)
        finally:
            _NODE_SCOPE.reset(token)
            if shared_slot:
                context.__dict__.pop(NODE_CHECKPOINT_KEY, None)

    return await checkpoint.run_step(
        name, args, _attempts, category="workflow_node", occurrence=occurrence
    )
