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

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from .durable import current_node_scope

if TYPE_CHECKING:
    from .builder import WorkflowNode
    from .executor import ExecutionContext

__all__ = ["run_effect"]


def _ledger_tenant(scope: Any) -> str:
    """The run's own tenant: a recovery sweep may resume it with none bound."""
    recorded = getattr(getattr(scope, "checkpoint", None), "tenant_id", None)
    if isinstance(recorded, str) and recorded:
        return recorded
    from baselith.core.context import get_tenant_or_default

    return get_tenant_or_default()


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
    from baselith.core.orchestration.idempotency import (
        ToolOutcomeUnknown,
        requires_idempotency,
    )
    from baselith.core.orchestration.ledger_factory import get_tool_ledger
    from baselith.core.orchestration.tool_effects import (
        claim_effect,
        effect_of_failure,
        effect_of_result,
        refusal_for,
        settle_effect,
    )
    from baselith.core.reasoning.react_failure import control_flow_errors

    if not requires_idempotency(category):
        return await call()

    scope = current_node_scope(context)
    ledger = get_tool_ledger() if scope is not None else None
    claim = await claim_effect(
        ledger,
        run_id=scope.ledger_run_id if scope is not None else "",
        tool=tool,
        args={"node": node.id},
        occurrence=0,
        tenant_id=_ledger_tenant(scope) if scope is not None else "",
        idempotent=idempotent,
    )
    if claim.held is not None:
        if claim.held.is_replayable:
            return claim.held.result
        raise refusal_for(tool, claim.held, claim.key or "")

    async def _settle(state: Any, detail: Any) -> None:
        await settle_effect(
            ledger, claim.key, state, detail, tool=tool, idempotent=idempotent
        )

    try:
        result = await call()
    except control_flow_errors():
        # Run control (a nested run that paused), not an outcome: the visit is
        # re-entered later and must be able to claim again.
        await _settle("failed", "interrupted")
        raise
    except asyncio.CancelledError:
        await _settle("unknown", "interrupted before the call answered")
        raise
    except Exception as exc:
        state = "failed" if idempotent else effect_of_failure(exc)
        await _settle(state, str(exc) or type(exc).__name__)
        if state == "unknown":
            raise ToolOutcomeUnknown(tool, claim.key or "") from exc
        raise
    ok = bool(getattr(result, "success", True))
    await _settle(effect_of_result(result, ok), result)
    return result
