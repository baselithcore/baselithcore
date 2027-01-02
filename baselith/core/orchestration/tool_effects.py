"""What is known about a tool call's effect, and when it may be repeated.

A call that failed is not always a call that did nothing. A payment whose
response never arrived was perhaps taken; a mail whose connection dropped after
the send was perhaps delivered. The runtime used to read both as "failed" and
let the next attempt run them again. This module is the one place that tells
the three cases apart, for every loop that runs tools:

``landed``
    The call returned. Its result is recorded and replayed, never repeated.
``failed``
    The call reported an error: nothing suggests the effect happened, so a later
    attempt may run it.
``unknown``
    The answer was lost: the deadline passed, the connection broke after it was
    open, or the process stopped half-way. The ledger keeps the call as
    ``unknown`` and nothing repeats it. A person finds out what happened and says
    so (``baselith ledger``), or the tool's author declares it ``idempotent``.

This is not exactly-once delivery, which cannot be had without the other
system's help. It is the promise that the runtime never repeats an effect on a
guess.

Every function here fails open: a ledger that cannot be reached costs the
deduplication, never the call (:class:`~baselith.core.orchestration.ledger_factory.BoundedLedger`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final, Literal

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.call_keys import derive_call_key
from baselith.core.orchestration.idempotency import (
    ToolCallInFlight,
    ToolLedger,
    ToolLedgerUnavailable,
    ToolOutcome,
    ToolOutcomeUnknown,
    claim_call,
)

logger = get_logger(__name__)

__all__ = [
    "OUTCOME_UNKNOWN_NOTE",
    "EffectClaim",
    "EffectState",
    "EffectUnknownError",
    "claim_effect",
    "effect_of_failure",
    "effect_of_result",
    "refusal_for",
    "settle_effect",
]

EffectState = Literal["landed", "failed", "unknown"]


class EffectUnknownError(RuntimeError):
    """The call was made and its answer cannot be read.

    For a tool to raise when it knows that much and the exception it holds does
    not say so: a response too large to keep, a reply that does not parse.
    """


#: Runtime narration for the model when a call's answer was lost. It is text the
#: loop writes, so it stays outside the untrusted envelope.
OUTCOME_UNKNOWN_NOTE: Final = (
    "The outcome is unknown: the call may have taken effect. Do not repeat it; "
    "say that it has to be checked."
)

#: The request was open when it broke, so the other side may have acted on it.
_LOST_ANSWER: Final = frozenset(
    {
        "BadStatusLine",
        "BrokenPipeError",
        "ChunkedEncodingError",
        "ConnectionAbortedError",
        "ConnectionResetError",
        "EffectUnknownError",
        "IncompleteRead",
        "ProtocolError",
        "ReadError",
        "ReadTimeout",
        "ReadTimeoutError",
        "RemoteDisconnected",
        "RemoteProtocolError",
        "SMTPServerDisconnected",
        "ServerDisconnectedError",
        "SocketTimeoutError",
        "WriteError",
        "WriteTimeout",
    }
)

#: The connection was never made, so nothing was asked of the other side.
_NEVER_SENT: Final = frozenset(
    {
        "ClientConnectorError",
        "ConnectError",
        "ConnectTimeout",
        "ConnectTimeoutError",
        "ConnectionRefusedError",
        "ConnectionTimeoutError",
        "EndpointConnectionError",
        "NameResolutionError",
        "NewConnectionError",
        "PoolTimeout",
        "gaierror",
    }
)

#: A transport failure that does not say on which side of the send it happened.
_TRANSPORT: Final = frozenset(
    {
        "ClientConnectionError",
        "ConnectionError",
        "Timeout",
        "TimeoutError",
        "TimeoutException",
        "TransportError",
    }
)

#: How far back the chain of causes is read. Wrappers are a few links deep; the
#: bound is for a chain that loops.
_MAX_CAUSES: Final = 8


def effect_of_failure(exc: BaseException) -> EffectState:
    """Whether a call that raised ``exc`` certainly did nothing, or perhaps did.

    Read from the exception and the chain it was raised from, by class name:
    HTTP clients do not share a base class, and importing them to ask would
    charge every process for all of them.

    An HTTP *error status* is an answer, so it counts as ``failed``. So does any
    exception that is not a transport failure: the tool is reporting its own
    error, and it is the one that knows.

    Args:
        exc: What the tool raised.

    Returns:
        ``"unknown"`` for an answer that was lost, else ``"failed"``.
    """
    names: set[str] = set()
    link: BaseException | None = exc
    for _ in range(_MAX_CAUSES):
        if link is None:
            break
        names.update(cls.__name__ for cls in type(link).__mro__)
        link = link.__cause__ or (
            None if link.__suppress_context__ else link.__context__
        )
    if names & _LOST_ANSWER:
        return "unknown"
    if names & _NEVER_SENT:
        return "failed"
    return "unknown" if names & _TRANSPORT else "failed"


def effect_of_result(result: Any, ok: bool) -> EffectState:
    """What a call that *returned* says about its effect.

    A failed :class:`~baselith.core.plugins.result.SkillResult` is a failure, so a
    later attempt may run it. A *partial* one is not: some of the effect is
    there, and running the whole call again would repeat that part, so its
    result is kept and replayed like a success.

    Args:
        result: What the tool returned.
        ok: Whether the call counts as a success.
    """
    if ok:
        return "landed"
    metadata = getattr(result, "metadata", None)
    if isinstance(metadata, dict) and metadata.get("partial"):
        return "landed"
    return "failed"


@dataclass(frozen=True)
class EffectClaim:
    """The answer to "may this call run?".

    Attributes:
        key: The ledger key to settle once the call ends; ``None`` when nothing
            records it (no ledger, or one that could not be reached).
        held: Set when the call must **not** run: its recorded outcome, the
            unresolved state of an earlier attempt, or ``unavailable`` when the
            ledger could not be asked and the run policy refuses that.
    """

    key: str | None = None
    held: ToolOutcome | None = None


async def claim_effect(
    ledger: ToolLedger | None,
    *,
    run_id: str,
    tool: str,
    args: Any,
    occurrence: int,
    tenant_id: str = "",
    legacy_key: str | None = None,
    idempotent: bool = False,
    block_repeats: bool = True,
) -> EffectClaim:
    """Claim one effectful call before it is made.

    Args:
        ledger: The ledger, or ``None`` when the deployment runs without one.
        run_id: Run the call belongs to (a scope's ledger id inside a scope).
        tool: Tool name.
        args: The arguments that were asked for; hashed, never stored.
        occurrence: How many identical calls the run already requested.
        tenant_id: Owning tenant, mixed into the key.
        legacy_key: The call's positional key, for rows written before the
            content-addressed scheme.
        idempotent: The author declared that repeating the call is harmless, so
            an unresolved earlier attempt does not stop this one.
        block_repeats: Also refuse the call while an *identical earlier one* of
            the run has no known outcome. Without it a model told that a payment
            timed out could simply ask for it again.

    Returns:
        The claim. With ``held`` set the caller must not run the tool.
    """
    if ledger is None:
        return EffectClaim()
    key = derive_call_key(run_id, tool, args, occurrence, tenant_id=tenant_id)
    claimed = False
    try:
        held = await claim_call(
            ledger, key, run_id=run_id, tool=tool, legacy_key=legacy_key
        )
        claimed = held is None
        if held is None and block_repeats and occurrence and not idempotent:
            held = await _unresolved_twin(
                ledger, run_id, tool, args, occurrence, tenant_id
            )
            if held is not None:
                # Nothing ran under this key: free it, so the call can be made
                # once the earlier one is resolved.
                await ledger.fail(key, "refused: an identical call is unresolved")
        elif held is not None and held.status == "in_flight" and not idempotent:
            # Whoever held it is gone, or is still at work and will write its own
            # outcome over this. Either way it is a question for a person.
            await _mark_unknown(ledger, key, "interrupted before its outcome was known")
    except Exception as exc:
        logger.warning(f"tool_ledger_begin_failed tool={tool} error={exc!r}")
        if idempotent or not _stops_without_ledger():
            return EffectClaim()  # ledger trouble does not block the call
        if claimed:
            # Ours, and not used: free it if the ledger can, or the retry this
            # refusal asks for would find a call in flight.
            await settle_effect(ledger, key, "failed", "refused", tool=tool)
        return EffectClaim(key=key, held=ToolOutcome(status="unavailable"))
    if held is not None and idempotent and not held.is_replayable:
        return EffectClaim(key=key)
    return EffectClaim(key=key, held=held)


def _stops_without_ledger() -> bool:
    """Whether the run policy refuses a call nobody can record; says so if it does."""
    from baselith.core.orchestration.governed_call import current_tool_call
    from baselith.core.orchestration.run_policy import TOOL_LEDGER
    from baselith.core.orchestration.run_policy_scope import fails_closed

    if not fails_closed(TOOL_LEDGER):
        return False
    record = current_tool_call()
    if record is not None:
        record.note("refused", ledger="unavailable")
    return True


async def _unresolved_twin(
    ledger: ToolLedger,
    run_id: str,
    tool: str,
    args: Any,
    occurrence: int,
    tenant_id: str,
) -> ToolOutcome | None:
    """The outcome of an identical earlier call nobody has resolved, if any.

    Only ``unknown`` counts. An earlier twin still ``in_flight`` is one this very
    turn is running at the same time, which the tool's author allowed.
    """
    for earlier in range(occurrence - 1, -1, -1):
        outcome = await ledger.lookup(
            derive_call_key(run_id, tool, args, earlier, tenant_id=tenant_id)
        )
        if outcome is not None and outcome.status == "unknown":
            return outcome
    return None


def refusal_for(tool: str, held: ToolOutcome, key: str = "") -> ToolCallInFlight:
    """The reason a held, unresolved call is not run, as an exception."""
    if held.status == "unknown":
        return ToolOutcomeUnknown(tool, key)
    if held.status == "unavailable":
        return ToolLedgerUnavailable(tool, key)
    return ToolCallInFlight(tool, key)


async def settle_effect(
    ledger: ToolLedger | None,
    key: str | None,
    state: EffectState,
    detail: Any,
    *,
    tool: str = "",
    idempotent: bool = False,
) -> None:
    """Record how a claimed call ended. Never raises for a ledger failure.

    The effect has already happened (or not) by the time this runs, so failing
    the run here would throw away a result the caller holds.

    Args:
        ledger: The ledger the claim was made on.
        key: The claim's key; ``None`` does nothing.
        state: What is known about the effect.
        detail: The result when it landed, else the reason.
        tool: Tool name, for the log.
        idempotent: Repeating the call is harmless, so a lost answer is recorded
            as a plain failure a later attempt may retry.
    """
    if ledger is None or key is None:
        return
    try:
        if state == "landed":
            await ledger.complete(key, detail)
        elif state == "unknown" and not idempotent:
            await _mark_unknown(ledger, key, str(detail))
        else:
            await ledger.fail(key, str(detail))
    except Exception as exc:
        logger.warning(f"tool_ledger_record_failed tool={tool} error={exc!r}")


async def _mark_unknown(ledger: ToolLedger, key: str, reason: str) -> None:
    """Record ``unknown``, or leave the claim ``in_flight`` on an older ledger.

    Both hold the key, so a ledger written before the state existed still keeps
    the call from being repeated.
    """
    mark = getattr(ledger, "mark_unknown", None)
    if mark is not None:
        await mark(key, reason)
