"""The idempotency-ledger half of a typed agent's tool dispatch.

Split from :mod:`baselith.core.agent._tool_dispatch` (module size cap): the claim
made before a call, the observation a held claim replays as, and the record of
how the call ended. What counts as an effect nobody knows about is decided in
:mod:`baselith.core.orchestration.tool_effects`, for every loop alike.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.idempotency import (
    derive_idempotency_key,
    requires_idempotency,
)
from baselith.core.orchestration.tool_effects import (
    EffectState,
    claim_effect,
    refusal_for,
    settle_effect,
)
from baselith.core.reasoning.react_tool_gate import gate_denial

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.agent.agent import Agent
    from baselith.core.orchestration.idempotency import ToolLedger
    from baselith.core.reasoning.react import ToolDefinition
    from baselith.core.services.llm.tool_calling import ToolCall

logger = get_logger(__name__)

__all__ = ["EMPTY_RESULT_NOTE", "claim_prepared", "resolve_ledger", "settle"]

#: Stands in for a tool that succeeded and returned nothing to show.
EMPTY_RESULT_NOTE = "(tool returned no output)"


def resolve_ledger(agent: Agent) -> ToolLedger | None:
    """The ledger for ``agent``: the injected one, or the shared default.

    Defaulting matters more than it looks. ``tool_ledger=None`` used to
    mean *no ledger at all*, so a typed agent re-ran a payment or an
    outbound webhook on every retry of the same run — the exact defect
    :mod:`baselith.core.orchestration.idempotency` exists to prevent, absent from
    the surface the quickstart teaches. It costs nothing when it is not
    needed: without a stable ``run_id`` there is nothing to deduplicate
    against, so the ledger stays untouched.

    Args:
        agent: The owning agent; the resolved ledger is cached on it.

    Returns:
        The ledger, or ``None`` when one cannot be built.
    """
    if agent._tool_ledger is not None:
        return agent._tool_ledger
    from baselith.core.orchestration.ledger_factory import (
        DurableLedgerUnavailable,
        get_tool_ledger,
    )

    try:
        agent._tool_ledger = get_tool_ledger()
    except DurableLedgerUnavailable:
        # Deliberately not swallowed. The operator asked for the durable
        # ledger by name; answering with *no* ledger would be worse than
        # the in-process fallback ``auto`` would have given, and the
        # opposite of what that setting promises.
        raise
    except Exception as exc:
        from baselith.core.orchestration.run_policy import TOOL_LEDGER
        from baselith.core.orchestration.run_policy_scope import fails_closed

        if fails_closed(TOOL_LEDGER):
            raise
        logger.warning(f"tool ledger unavailable, calls are not deduped: {exc}")
        return None
    return agent._tool_ledger


async def claim_prepared(
    agent: Agent,
    definition: ToolDefinition,
    call: ToolCall,
    *,
    run_id: str | None,
    step: int,
    occurrence: int,
    tenant_id: str | None,
) -> tuple[str | None, tuple[str, bool] | None]:
    """Claim an approved call in the ledger, before it runs.

    Three conditions must hold for a claim: a ledger is available, the run has a
    stable ``run_id`` (without one there is nothing to deduplicate against: a
    fresh id per attempt is a different call by definition), and the tool is not
    ``read_only``. A ledger that cannot be reached is not a fourth one: the call
    runs, unrecorded, unless the run policy stops it, exactly as in the ReAct loop.

    Returns:
        ``(key, outcome)``. ``outcome`` is the ``(observation, ok)`` to return in
        the tool's place, or ``None`` when the call may run; ``key`` is what
        :func:`settle` records the result under, or ``None``.
    """
    if not run_id or not requires_idempotency(definition.category):
        return None, None
    ledger = agent._ledger()
    if ledger is None:
        return None, None
    if tenant_id is None:
        from baselith.core.context import get_tenant_or_default

        tenant_id = get_tenant_or_default()
    claim = await claim_effect(
        ledger,
        run_id=run_id,
        tool=call.name,
        args=call.arguments,
        occurrence=occurrence,
        tenant_id=tenant_id,
        legacy_key=derive_idempotency_key(run_id, step, call.name, call.arguments),
        idempotent=definition.idempotent,
        block_repeats=definition.category_declared,
    )
    if claim.held is None:
        return claim.key, None
    return claim.key, _replayed(call.name, claim.key or "", claim.held)


async def settle(
    agent: Agent,
    definition: ToolDefinition,
    key: str | None,
    state: EffectState,
    detail: Any,
) -> None:
    """Record how a claimed call ended; a ledger failure is logged, not raised."""
    if key is None:
        return
    await settle_effect(
        agent._ledger(),
        key,
        state,
        detail,
        tool=definition.name,
        idempotent=definition.idempotent,
    )


def _replayed(tool_name: str, key: str, held: Any) -> tuple[str, bool]:
    """Turn a held ledger entry into an observation without re-running."""
    if not held.is_replayable:
        # Claimed already, and nobody knows how it ended. Re-running an effectful
        # call on a maybe is the defect the ledger exists to prevent, so the
        # model is told rather than the tool being called again.
        refusal = refusal_for(tool_name, held, key)
        logger.warning(str(refusal))
        return gate_denial(tool_name, refusal), False
    logger.info(f"agent tool {tool_name} replayed from ledger")
    observation = (
        held.result
        if isinstance(held.result, str)
        else json.dumps(held.result, default=str)
    )
    # A row written before the empty-result guard existed (or by another
    # writer) can still be empty, and this is the one remaining route to an
    # empty ``tool_result`` content block on the wire.
    observation = observation or EMPTY_RESULT_NOTE
    # A stored observation is verbatim what the model saw last time, envelope
    # included; the ``Error`` prefix there is runtime-authored (tool text is
    # sealed inside the envelope and cannot forge one), so it still reads as
    # the failure flag it was.
    return observation, not observation.startswith("Error")
