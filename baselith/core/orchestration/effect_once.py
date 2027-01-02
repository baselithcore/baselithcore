"""Make one outside call at most once per place in a durable run.

The steps every runtime with effects needs around a call: claim it on the tool
ledger, replay it when it is already there, refuse it when an earlier attempt
ended without anyone knowing how, and settle it under the rules of
:mod:`baselith.core.orchestration.tool_effects`. The Agent and ReAct loops do
this inside their own dispatch; a workflow node, a batch of parallel calls, a
Tree-of-Thoughts script and a browser action use this function.

The caller names the *place* (``scope``, ``args``, ``occurrence``). Without a
scope there is no place to come back to, so nothing is recorded.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

__all__ = ["effect_once", "reported_failure"]


def reported_failure(result: Any) -> str | None:
    """What a tool that *returned* says about its failure, ``None`` for none.

    Only a failed :class:`~baselith.core.plugins.result.SkillResult` counts. A
    partial one still carries its data, and a mapping with a ``status`` of
    ``failed`` may be the answer that was asked for.
    """
    from baselith.core.plugins.result import SkillResult

    if not isinstance(result, SkillResult) or result.success:
        return None
    if result.metadata.get("partial"):
        return None
    return result.message or result.error_code or "the tool reported a failure"


def _ledger_run(scope: Any) -> str:
    """The id keys are made from: a scope's own, else its run's."""
    own = getattr(scope, "ledger_run_id", None)
    return str(own or getattr(scope, "run_id", ""))


def _ledger_tenant(scope: Any) -> str:
    """The run's own tenant: a recovery sweep may resume it with none bound."""
    recorded = getattr(getattr(scope, "checkpoint", None), "tenant_id", None)
    if isinstance(recorded, str) and recorded:
        return recorded
    from baselith.core.context import get_tenant_or_default

    return get_tenant_or_default()


async def effect_once(
    call: Callable[[], Awaitable[Any]],
    *,
    tool: str,
    category: str,
    scope: Any | None,
    args: Any,
    occurrence: int = 0,
    idempotent: bool = False,
) -> Any:
    """Make ``call``, unless the ledger already answers for it.

    Args:
        call: Zero-argument coroutine factory making the call.
        tool: The name the call is recorded under.
        category: Its autonomy category; ``read_only`` is just called.
        scope: The checkpoint scope the call is made in, ``None`` outside a
            durable run.
        args: What tells the call from others of the scope; hashed, not stored.
        occurrence: How many identical calls the scope already asked for.
        idempotent: Repeating the call is harmless.

    Returns:
        What the call returned, or what it returned the first time.

    Raises:
        ToolCallInFlight: An earlier attempt ended without anyone knowing how
            (or this one just did, as ``ToolOutcomeUnknown``).
    """
    from baselith.core.orchestration.governed_call import note_replayed
    from baselith.core.orchestration.idempotency import (
        ToolOutcomeUnknown,
        requires_idempotency,
    )
    from baselith.core.orchestration.ledger_factory import get_tool_ledger
    from baselith.core.orchestration.run_failure import steers_run
    from baselith.core.orchestration.tool_effects import (
        claim_effect,
        effect_of_failure,
        effect_of_result,
        refusal_for,
        settle_effect,
    )

    if not requires_idempotency(category):
        return await call()

    ledger = get_tool_ledger() if scope is not None else None
    claim = await claim_effect(
        ledger,
        run_id=_ledger_run(scope),
        tool=tool,
        args=args,
        occurrence=occurrence,
        tenant_id=_ledger_tenant(scope) if scope is not None else "",
        idempotent=idempotent,
    )
    if claim.held is not None:
        note_replayed(known=claim.held.is_replayable)
        if claim.held.is_replayable:
            return claim.held.result
        raise refusal_for(tool, claim.held, claim.key or "")

    async def _settle(state: Any, detail: Any) -> None:
        await settle_effect(
            ledger, claim.key, state, detail, tool=tool, idempotent=idempotent
        )

    try:
        result = await call()
    except asyncio.CancelledError:
        await _settle("unknown", "interrupted before the call answered")
        raise
    except Exception as exc:
        if steers_run(exc):
            # Run control (a nested run that paused), not an outcome: the place
            # is re-entered later and must be able to claim again.
            await _settle("failed", "interrupted")
            raise
        state = "failed" if idempotent else effect_of_failure(exc)
        await _settle(state, str(exc) or type(exc).__name__)
        if state == "unknown":
            raise ToolOutcomeUnknown(tool, claim.key or "") from exc
        raise
    ok = bool(getattr(result, "success", True))
    await _settle(effect_of_result(result, ok), result)
    return result
