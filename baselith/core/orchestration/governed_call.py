"""One tool call, from the decision to the record of how it ended.

:func:`~baselith.core.orchestration.enforcement.enforce_tool_invocation` decides
whether a call may run. Alone it cannot say what came of it: the caller runs the
tool, and the audit trail used to record that a call was *allowed* as if it had
succeeded. :func:`governed_call` is the whole path: the chokepoint, the call, its
outcome, one audit record and the ``post`` hooks.

A loop that gates a turn's calls in order and then overlaps them cannot use one
function. It uses the same two halves: :func:`gate_call` with a
:class:`ToolCallRecord`, then :meth:`ToolCallRecord.run` around the call. While a
record is attached the chokepoint hands its decision to it instead of writing it,
so a call still leaves **one** record of how it ended:

``success``
    The tool returned a result.
``failure``
    It raised, or returned a result that says it failed.
``unknown``
    The answer was lost (:mod:`baselith.core.orchestration.tool_effects`): the
    call may have taken effect.
``refused``
    A control said no, or the turn stopped before the call was made.

A call that can have an effect leaves a ``tool.start`` record first, written
before the call is made and carrying the same ``call_id``. A process killed in the
middle of it leaves that one alone: proof that the call was let through, and that
nobody saw it end. The idempotency ledger is no substitute: it needs a run to key
on, may live in memory, lets the call through when it cannot be reached, and does
not say who the call was for.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Final, TypeVar

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.tool_audit import (
    RECORD_KEY,
    CallOutcome,
    audited_run_id,
    context_run_id,
    emit_tool_audit,
    emit_tool_audit_detached,
)

if TYPE_CHECKING:
    from baselith.core.orchestration.tool_effects import EffectState

logger = get_logger(__name__)

__all__ = [
    "NOT_MADE",
    "ToolCallRecord",
    "current_tool_call",
    "gate_call",
    "governed_call",
    "note_outcome",
    "note_replayed",
    "outcome_of_error",
    "outcome_of_result",
]

_T = TypeVar("_T")

#: Reason recorded for a call the gate allowed and the loop never made.
NOT_MADE: Final = "allowed, but the turn ended before the call was made"

_FAILED_STATUS: Final = frozenset({"error", "failed", "failure"})

#: The record of the call now running, for the code underneath it.
_CURRENT: ContextVar[ToolCallRecord | None] = ContextVar(
    "baselith_tool_call_record", default=None
)


def current_tool_call() -> ToolCallRecord | None:
    """The record of the tool call this code runs inside, if any."""
    return _CURRENT.get()


def note_outcome(ok: bool, effect: EffectState, raw: Any = None) -> None:
    """Tell the running call's record how it ended, when the value does not say.

    A failure the tool itself noted before is kept.

    Args:
        ok: Whether the caller counts the call as a success.
        effect: What it knows about the effect.
        raw: The tool's own return value, which may report a failure in a shape
            the loop does not read, or the exception the tool raised.
    """
    record = _CURRENT.get()
    if record is None:
        return
    if isinstance(raw, BaseException):
        record.note_error(raw)
    if effect == "unknown":
        record.note("unknown")
        return
    outcome = outcome_of_result(raw) if ok else "failure"
    if outcome == "failure" or record.noted is None:
        record.note(outcome)


def note_replayed(*, known: bool) -> None:
    """Record that the ledger answered for the running call: nothing was sent.

    Args:
        known: The earlier attempt's result was recorded and is returned.
            Otherwise nobody knows how it ended, and neither does this record.
    """
    record = _CURRENT.get()
    if record is not None and record.noted != "refused":
        record.note("success" if known else "unknown", replayed=True)


def outcome_of_result(result: Any) -> CallOutcome:
    """Whether a returned value is a result or the tool's own report of a failure.

    Reads the shapes tools use: a ``success`` attribute (``SkillResult``), and in
    a mapping ``isError`` (MCP), ``success``/``ok`` false, a ``status`` of
    ``error``/``failed`` or a non-empty ``error``. Text is never guessed at.
    """
    if isinstance(result, Mapping):
        status = result.get("status")
        failed = (
            result.get("isError") is True
            or result.get("success") is False
            or result.get("ok") is False
            or (isinstance(status, str) and status.lower() in _FAILED_STATUS)
            or bool(result.get("error"))
        )
    else:
        failed = getattr(result, "success", None) is False
    return "failure" if failed else "success"


def outcome_of_error(
    exc: BaseException, category: str, *, idempotent: bool = False
) -> CallOutcome:
    """Whether a call that raised ``exc`` failed, or perhaps took effect.

    Args:
        exc: What left the call.
        category: Its autonomy category. A read has no effect to wonder about.
        idempotent: Repeating the call is harmless.
    """
    from baselith.core.orchestration.idempotency import (
        ToolCallInFlight,
        ToolLedgerUnavailable,
    )
    from baselith.core.orchestration.tool_effects import effect_of_failure

    if isinstance(exc, ToolLedgerUnavailable):
        return "refused"  # never made
    if isinstance(exc, ToolCallInFlight):
        return "unknown"
    if category == "read_only" or idempotent:
        return "failure"
    if isinstance(exc, asyncio.CancelledError) or effect_of_failure(exc) == "unknown":
        return "unknown"
    return "failure"


class ToolCallRecord:
    """The audit record of one call, held until its outcome is known.

    Empty until the chokepoint allows the call (:meth:`hold`); a refused call is
    recorded by the chokepoint itself and leaves this empty. Written once, by
    whichever of :meth:`run`, :meth:`settle` and :meth:`abandon` comes first.
    """

    __slots__ = (
        "_args",
        "_category",
        "_context",
        "_details",
        "_fields",
        "_outcome",
        "_started",
        "tool_name",
    )

    def __init__(self) -> None:
        self.tool_name = ""
        self._category = ""
        self._args: Any = None
        self._context: Mapping[str, Any] | None = None
        self._fields: dict[str, Any] = {}
        self._details: dict[str, Any] = {}
        self._outcome: CallOutcome | None = None
        self._started: float | None = None

    @property
    def open(self) -> bool:
        """Whether the call was allowed and its outcome is not recorded yet."""
        return self._context is not None

    @property
    def noted(self) -> CallOutcome | None:
        """What the code inside the call has said about its outcome so far."""
        return self._outcome

    def hold(
        self,
        context: Mapping[str, Any],
        tool_name: str,
        category: str,
        args: Any | None,
        **fields: Any,
    ) -> None:
        """Take over the record of a call the chokepoint just allowed."""
        self.tool_name = tool_name
        self._category = category
        self._args = args
        self._fields = fields
        self._details = {
            "call_id": uuid.uuid4().hex,
            "run_id": audited_run_id(context) or uuid.uuid4().hex,
        }
        self._context = context

    async def announce(self) -> None:
        """Write that an allowed call with a possible effect is about to be made.

        Before the call and awaited, so a durable sink holds it whatever happens
        next. A read has nothing to leave behind and keeps its single record.
        """
        from baselith.core.orchestration.idempotency import requires_idempotency

        if self._context is None or not requires_idempotency(self._category):
            return
        await emit_tool_audit(
            self._context,
            self.tool_name,
            self._category,
            self._args,
            **self._fields,
            extra=dict(self._details),
            starting=True,
        )

    def note(self, outcome: CallOutcome | None = None, **details: Any) -> None:
        """Add what the code inside the call knows about it.

        Args:
            outcome: How the call ended, when the returned value does not say.
            **details: Extra details of the record. Never a value of the call.
        """
        if outcome is not None:
            self._outcome = outcome
        self._details.update(details)

    def note_error(self, exc: BaseException) -> None:
        """Name what ended the call by type and code, never by its message."""
        from baselith.core.orchestration.step_record import call_error_code

        self._details.setdefault("error_type", type(exc).__name__)
        self._details.setdefault("error_code", call_error_code(exc))

    async def run(
        self,
        call: Callable[[], Awaitable[_T]],
        *,
        idempotent: bool = False,
        post: bool = False,
    ) -> _T:
        """Make the call and record how it ended.

        Args:
            call: Makes the call.
            idempotent: Repeating the call is harmless, so a lost answer counts
                as a failure.
            post: Also dispatch the ``post`` hooks (a loop with its own
                dispatch leaves it off).

        Returns:
            What the call returned.

        Raises:
            BaseException: Whatever the call raised, after recording it.
        """
        if self._context is None:
            return await call()
        context = self._context
        self._started = time.perf_counter()
        token = _CURRENT.set(self)
        try:
            result = await call()
        except BaseException as exc:
            outcome = self._outcome
            if outcome not in ("failure", "unknown"):
                outcome = outcome_of_error(exc, self._category, idempotent=idempotent)
            self.note_error(exc)
            if not isinstance(exc, Exception):
                # Cancelled, or the process is going down: awaiting here could
                # be interrupted again before the record is written.
                self._close(outcome)
                raise
            await self.settle(outcome)
            if post:
                await self._dispatch_post(context, ok=False, result=str(exc))
            raise
        finally:
            _CURRENT.reset(token)
        outcome = self._outcome or outcome_of_result(result)
        await self.settle(outcome)
        if post:
            await self._dispatch_post(context, ok=outcome == "success", result=result)
        return result

    async def settle(self, outcome: CallOutcome, **details: Any) -> None:
        """Write the record with ``outcome``; a no-op once written."""
        closing = self._take(outcome, details)
        if closing is not None:
            context, fields = closing
            await emit_tool_audit(
                context, self.tool_name, self._category, self._args, **fields
            )

    def abandon(self, reason: str) -> None:
        """Record an allowed call that was never made.

        A no-op once the call started (:meth:`run` records how it ends) or the
        record is written.
        """
        if self._started is None:
            self._close("refused", blocked=reason)

    def _close(self, outcome: CallOutcome, *, blocked: str | None = None) -> None:
        closing = self._take(outcome, {}, blocked=blocked)
        if closing is not None:
            context, fields = closing
            emit_tool_audit_detached(
                context, self.tool_name, self._category, self._args, **fields
            )

    def _take(
        self,
        outcome: CallOutcome,
        details: Mapping[str, Any],
        *,
        blocked: str | None = None,
    ) -> tuple[Mapping[str, Any], dict[str, Any]] | None:
        from baselith.core.orchestration.step_record import report_ended_call

        context = self._context
        if context is None:
            return None
        self._context = None
        started = self._started
        elapsed = 0.0 if started is None else (time.perf_counter() - started) * 1000
        extra = report_ended_call(
            context,
            self.tool_name,
            self._category,
            outcome,
            duration_ms=elapsed,
            details={**self._details, **details},
            replayed=bool(details.get("replayed")),
        )
        return context, {
            **self._fields,
            "outcome": outcome,
            "blocked": blocked,
            "duration_ms": elapsed,
            "extra": extra,
        }

    async def _dispatch_post(
        self, context: Mapping[str, Any], *, ok: bool, result: Any
    ) -> None:
        from baselith.core.orchestration.parallel_hooks import dispatch_parallel_post

        started = self._started or time.perf_counter()
        await dispatch_parallel_post(
            context.get("tool_hooks"),
            self.tool_name,
            self._category,
            ok=ok,
            elapsed_ms=(time.perf_counter() - started) * 1000,
            args=self._args,
            result=result,
            tenant_id=context.get("tenant_id"),
            agent_id=context.get("agent_id"),
            run_id=context_run_id(context),
        )


async def gate_call(
    context: Mapping[str, Any] | None,
    tool_name: str,
    category: str = "read_only",
    *,
    args: Any | None = None,
    accepts_rewrite: bool = False,
    record: ToolCallRecord | None = None,
    required_scope: str | None = None,
) -> Any | None:
    """Put one call through the chokepoint, holding its audit record.

    On return a call with a possible effect is already on the audit trail
    (:meth:`ToolCallRecord.announce`), whether or not it is ever made.

    Args:
        context: The gate context. An empty one still passes the controls that
            need nothing on it: plugin permissions, process-wide hooks, rate
            limit and audit.
        tool_name: The tool.
        category: Its autonomy category.
        args: Its arguments.
        accepts_rewrite: The caller runs with the arguments this returns.
        record: Receives the decision, to be written when the call ends.
            Without one the chokepoint writes its decision, as it does for
            every direct caller.
        required_scope: The scope a delegation needs to run the tool.

    Returns:
        The redacted arguments to run with, or ``None`` for the original ones.

    Raises:
        Exception: Whatever
            :func:`~baselith.core.orchestration.enforcement.enforce_tool_invocation`
            raises for a refused call.
    """
    from baselith.core.orchestration.enforcement import enforce_tool_invocation

    if record is not None:
        context = {**(context or {}), RECORD_KEY: record}
    rewritten = await enforce_tool_invocation(
        context,
        tool_name,
        category,
        args=args,
        accepts_rewrite=accepts_rewrite,
        required_scope=required_scope,
    )
    if record is not None:
        try:
            await record.announce()
        except BaseException:  # cancelled while writing: the call is never made
            record.abandon(NOT_MADE)
            raise
    return rewritten


async def governed_call(
    context: Mapping[str, Any] | None,
    tool_name: str,
    category: str,
    call: Callable[[Any], Awaitable[_T]],
    *,
    args: Any | None = None,
    accepts_rewrite: bool = True,
    idempotent: bool = False,
    required_scope: str | None = None,
) -> _T:
    """Control, make and record one tool call.

    Args:
        context: The gate context (see :func:`gate_call`).
        tool_name: The tool, as contracts, hooks and the audit trail know it.
        category: Its autonomy category.
        call: Makes the call with the arguments it is given.
        args: The arguments asked for.
        accepts_rewrite: ``call`` really runs with what it is given, so a hook
            may have the arguments redacted.
        idempotent: Repeating the call is harmless.
        required_scope: The scope a delegation needs to run the tool.

    Returns:
        What ``call`` returned.

    Raises:
        PermissionError: The redacted arguments lost the shape of the original
            ones (never falls back to the unredacted ones).
        Exception: A refusal of the chokepoint, or what ``call`` raised.
    """
    record = ToolCallRecord()
    rewritten = await gate_call(
        context,
        tool_name,
        category,
        args=args,
        accepts_rewrite=accepts_rewrite,
        record=record,
        required_scope=required_scope,
    )
    if rewritten is not None and isinstance(args, dict) != isinstance(rewritten, dict):
        reason = "redacted arguments do not match the call's shape"
        record.abandon(reason)
        raise PermissionError(f"{tool_name}: {reason}")
    final = args if rewritten is None else rewritten
    return await record.run(lambda: call(final), idempotent=idempotent, post=True)
