"""The idempotency-ledger half of a typed agent's tool dispatch.

Split from :mod:`baselith.core.agent._tool_dispatch` (module size cap): the key
a call is claimed under and the observation a held claim replays as.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.idempotency import (
    ToolCallInFlight,
    derive_call_key,
    derive_idempotency_key,
    requires_idempotency,
)
from baselith.core.reasoning.react_tool_gate import gate_denial

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.agent.agent import Agent
    from baselith.core.reasoning.react import ToolDefinition
    from baselith.core.services.llm.tool_calling import ToolCall

logger = get_logger(__name__)

__all__ = ["EMPTY_RESULT_NOTE", "ledger_keys", "replayed"]

#: Stands in for a tool that succeeded and returned nothing to show.
EMPTY_RESULT_NOTE = "(tool returned no output)"


def ledger_keys(
    agent: Agent,
    definition: ToolDefinition,
    call: ToolCall,
    run_id: str | None,
    step: int,
    occurrence: int,
    tenant_id: str | None,
) -> tuple[str, str] | None:
    """``(key, legacy_key)`` for this call, or ``None`` when it needs none.

    Three conditions must hold: a ledger is available, the caller gave a
    stable ``run_id`` (without one there is nothing to deduplicate against — a
    fresh id per attempt is a different call by definition), and the tool is
    not ``read_only``.
    """
    if not run_id or not requires_idempotency(definition.category):
        return None
    if agent._ledger() is None:
        return None
    if tenant_id is None:
        from baselith.core.context import get_tenant_or_default

        tenant_id = get_tenant_or_default()
    key = derive_call_key(
        run_id, call.name, call.arguments, occurrence, tenant_id=tenant_id
    )
    return key, derive_idempotency_key(run_id, step, call.name, call.arguments)


def replayed(tool_name: str, key: str, held: Any) -> tuple[str, bool]:
    """Turn a held ledger entry into an observation without re-running."""
    if not held.is_replayable:
        # Claimed by someone else and unresolved. Re-running an effectful call
        # on a maybe is the defect the ledger exists to prevent, so the model
        # is told rather than the tool being called again.
        in_flight = ToolCallInFlight(tool_name, key)
        logger.warning(str(in_flight))
        return gate_denial(tool_name, in_flight), False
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
