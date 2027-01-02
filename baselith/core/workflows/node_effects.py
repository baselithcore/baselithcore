"""One effect per node visit, for the nodes that act on the outside world.

A TOOL node and an HTTP node that writes do the same thing a model's tool call
does, and had none of its protection: a run resumed after a crash sent the
request again, and ``retries`` sent it again after a timeout. Their calls now go
through the ledger the Agent and ReAct loops use, under the rules of
:mod:`baselith.core.orchestration.tool_effects`:

* a call that finished is replayed, not repeated, when the visit is re-entered;
* a call that reported a failure may be retried (``retries``, or a resume);
* a call whose answer was lost is **not**: the node fails with the reason, the
  row stays ``unknown``, and a person resolves it.

The key is the node *visit*, which makes exactly one call, and not the call's
arguments: a template that renders the current time would otherwise name a new
effect on every attempt. Without a checkpoint there is no visit to come back to,
so nothing is recorded; a lost answer is still never retried.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from .durable import current_node_scope

if TYPE_CHECKING:
    from .builder import WorkflowNode
    from .executor import ExecutionContext

__all__ = ["run_effect"]


async def run_effect(
    node: WorkflowNode,
    context: ExecutionContext,
    call: Callable[[], Awaitable[Any]],
    *,
    tool: str,
    category: str,
    idempotent: bool = False,
) -> Any:
    """Make one node's outside call, at most once per visit.

    Args:
        node: The node being visited.
        context: Its execution context.
        call: Zero-argument coroutine factory making the call.
        tool: The name the call is recorded under.
        category: Its autonomy category; ``read_only`` is just called.
        idempotent: Repeating the call is harmless.

    Returns:
        What the call returned, or what it returned the first time.

    Raises:
        ToolCallInFlight: An earlier attempt at this visit ended without anyone
            knowing how (or this one just did, as ``ToolOutcomeUnknown``).
    """
    # Lazy: ``baselith.core.workflows`` must stay importable without orchestration.
    from baselith.core.orchestration.effect_once import effect_once

    return await effect_once(
        call,
        tool=tool,
        category=category,
        scope=current_node_scope(context),
        args={"node": node.id},
        idempotent=idempotent,
    )
