"""What a run's checkpoint records about its calls besides their results.

A recorded step used to say that a tool was called and when it was done: a call
that failed read like one that worked, and a call a control refused left nothing.
Every step now carries an ``outcome``, a ``duration_ms`` and, unless it succeeded,
an ``error_code`` from a closed list. What never becomes a step goes under
:attr:`~baselith.core.orchestration.checkpoint.Checkpoint.notes`:

``calls``
    Refused calls, calls that raised (a step is recorded only when it returns)
    and calls made outside a step, at most :data:`MAX_NOTED_CALLS`.
``references``
    Ids and scores of the documents and memories the run was given.

Names, ids, numbers and codes only: never an argument, a result or a text. Notes
are saved with the next write of the run, so they cost no write of their own.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "MAX_NOTED_CALLS",
    "MAX_REFERENCES",
    "REFUSAL_CODES",
    "STEP_ERROR_CODES",
    "StepWatch",
    "adopt_references",
    "call_error_code",
    "note_references",
    "note_rejected_call",
    "refusal_code",
    "report_call",
    "report_ended_call",
    "report_refusal",
    "watch_step",
]

#: Why a call or a model turn that started did not succeed.
STEP_ERROR_CODES: Final = frozenset(
    {
        "budget_exceeded",
        "cancelled",
        "outcome_unknown",
        "provider_unavailable",
        "step_failed",
        "timeout",
        "tool_failed",
    }
)

#: Why a call was never made.
REFUSAL_CODES: Final = frozenset(
    {
        "approval_denied",
        "approval_pending",
        "budget_exceeded",
        "cancelled",
        "contract_violation",
        "delegation_scope",
        "destructive_not_allowed",
        "hook_denied",
        "invalid_arguments",
        "not_made",
        "plugin_permission",
        "rate_limited",
        "refused",
        "run_policy",
        "run_stopped",
        "unknown_tool",
    }
)

#: Calls noted per run; later ones are only counted (``calls_dropped``).
MAX_NOTED_CALLS: Final = 200
#: References kept per kind.
MAX_REFERENCES: Final = 50

#: The code of a call that nothing closer described.
_DEFAULT_CODES: Final[Mapping[str, str]] = {
    "failure": "tool_failed",
    "refused": "not_made",
    "unknown": "outcome_unknown",
}
_MAX_ID_CHARS: Final = 200
#: A tool name fit to be stored. An unknown tool's name is whatever the model wrote.
_TOOL_NAME: Final = re.compile(r"[\w.:/-]{1,200}")
#: Context key for references met before the run has a checkpoint.
_PENDING_REFERENCES: Final = "_run_references"


def call_error_code(exc: BaseException, *, default: str = "tool_failed") -> str:
    """The code of a call that ``exc`` ended (one of :data:`STEP_ERROR_CODES`).

    ``provider_unavailable`` is a model turn's: a tool that cannot reach its own
    service raises the same classes, and the provider is not what is down.
    """
    from baselith.core.orchestration.run_failure import (
        BUDGET_EXCEEDED,
        RUN_FAILED,
        failure_code,
    )

    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, TimeoutError):
        return "timeout"
    code = failure_code(exc)
    tool_call = default == "tool_failed"
    if code == RUN_FAILED or (tool_call and code != BUDGET_EXCEEDED):
        return default
    return code


def refusal_code(exc: BaseException) -> str:
    """The code of a refusal raised by the chokepoint (one of :data:`REFUSAL_CODES`)."""
    from baselith.core.orchestration.autonomy import (
        ApprovalPendingError,
        ApprovalRequiredError,
    )
    from baselith.core.orchestration.contract import ContractViolationError
    from baselith.core.orchestration.hook_decisions import ToolHookDenied
    from baselith.core.orchestration.limits import BudgetExceededError
    from baselith.core.orchestration.rate_limit import ToolRateLimitExceededError
    from baselith.core.orchestration.run_control import RunStoppedError
    from baselith.core.orchestration.run_policy import RunPolicyError
    from baselith.core.orchestration.run_policy_gate import DelegatedScopeError
    from baselith.core.plugins.access import ToolNotPermittedError

    codes: tuple[tuple[type[BaseException], str], ...] = (
        (ApprovalPendingError, "approval_pending"),
        (ApprovalRequiredError, "approval_denied"),
        (ContractViolationError, "contract_violation"),
        (RunPolicyError, "run_policy"),
        (DelegatedScopeError, "delegation_scope"),
        (ToolNotPermittedError, "plugin_permission"),
        (ToolHookDenied, "hook_denied"),
        (BudgetExceededError, "budget_exceeded"),
        (ToolRateLimitExceededError, "rate_limited"),
        (RunStoppedError, "run_stopped"),
        (asyncio.CancelledError, "cancelled"),
    )
    return next((code for kind, code in codes if isinstance(exc, kind)), "refused")


def _told(outcome: str, duration_ms: float, error_code: str | None) -> dict[str, Any]:
    told: dict[str, Any] = {"outcome": outcome, "duration_ms": round(duration_ms, 1)}
    if outcome != "success":
        told["error_code"] = error_code or "tool_failed"
    return told


# --------------------------------------------------------------------------- #
# Steps
# --------------------------------------------------------------------------- #


class StepWatch:
    """How one executing step went, for its trajectory line and its event."""

    __slots__ = ("_name", "_reported", "_started")

    def __init__(self, name: str) -> None:
        self._name = name
        self._reported: tuple[str, str | None] | None = None
        self._started = time.perf_counter()

    def takes(self, tool_name: str, outcome: str, error_code: str | None) -> bool:
        """Accept the outcome of the call this step *is*; False for any other.

        A step may run further governed calls inside (a crew member, a workflow
        node). Theirs is not the step's outcome.
        """
        if self._name != tool_name and not self._name.endswith(f"/{tool_name}"):
            return False
        self._reported = (outcome, error_code)
        return True

    def returned(self, result: Any) -> dict[str, Any]:
        """``outcome``, ``duration_ms`` and ``error_code`` of a step that returned."""
        from baselith.core.orchestration.governed_call import outcome_of_result

        if self._reported is not None:
            outcome, code = self._reported
        else:
            failed = isinstance(result, Mapping) and result.get("is_error") is True
            outcome = "failure" if failed else outcome_of_result(result)
            code = "step_failed"
        return _told(outcome, self._elapsed(), code)

    def raised(self, exc: BaseException) -> dict[str, Any]:
        """The same, of a step that ``exc`` ended."""
        if self._reported is not None and self._reported[0] != "success":
            outcome, code = self._reported
        else:
            outcome, code = "failure", call_error_code(exc, default="step_failed")
        return _told(outcome, self._elapsed(), code)

    def _elapsed(self) -> float:
        return (time.perf_counter() - self._started) * 1000


_WATCH: ContextVar[StepWatch | None] = ContextVar("baselith_step_watch", default=None)


@contextmanager
def watch_step(root: Any, meta: Mapping[str, Any]) -> Iterator[StepWatch]:
    """Time the step running inside the block, and record it if it raises.

    A step that returns is recorded by the caller, with
    :meth:`StepWatch.returned`. One that raised is not a step (a resume runs it
    again), so it is noted and its ``tool_result`` event published from here. A
    run pausing for approval has not failed: its pending request tells the story.

    Args:
        root: The run's checkpoint manager.
        meta: ``tool_name``, ``category`` and ``cursor`` of the step.
    """
    from baselith.core.orchestration.autonomy import ApprovalPendingError

    watch = StepWatch(str(meta["tool_name"]))
    token = _WATCH.set(watch)
    try:
        yield watch
    except ApprovalPendingError:
        raise
    except BaseException as exc:
        told = watch.raised(exc)
        _note_call(root, str(meta["tool_name"]), str(meta["category"]), told)
        _publish(root.run_id, {**meta, "replayed": False, **told})
        raise
    finally:
        _WATCH.reset(token)


# --------------------------------------------------------------------------- #
# Calls outside a step
# --------------------------------------------------------------------------- #


def report_call(
    context: Mapping[str, Any],
    tool_name: str,
    category: str,
    outcome: str,
    *,
    duration_ms: float = 0.0,
    error_code: str | None = None,
) -> None:
    """Tell the run, its event feed and the metrics how one governed call ended.

    Args:
        context: The gate context the call was decided on.
        tool_name: The tool.
        category: Its autonomy category.
        outcome: ``success``, ``failure``, ``refused`` or ``unknown``.
        duration_ms: How long it ran.
        error_code: Why it did not succeed.
    """
    try:
        from baselith.core.observability.tool_metrics import (
            UNKNOWN_TOOL,
            record_tool_call,
        )

        made = outcome != "refused"
        # A name the model made up is not a tool, and must not become a label.
        label = UNKNOWN_TOOL if error_code == "unknown_tool" else tool_name
        record_tool_call(label, category, outcome, duration_ms if made else None)
        watch = _WATCH.get()
        if made and watch is not None and watch.takes(tool_name, outcome, error_code):
            return  # the step that is this call records it
        told = _told(outcome, duration_ms, error_code)
        checkpoint = context.get("checkpoint")
        run_id = _note_call(checkpoint, tool_name, category, told)
        if run_id is None:
            from baselith.core.orchestration.tool_audit import audited_run_id

            run_id = audited_run_id(context)
        _publish(run_id, {"tool_name": tool_name, "category": category, **told})
    except Exception:  # observability must not break the tool path
        logger.warning("tool_call_not_reported tool=%s", tool_name, exc_info=True)


def report_ended_call(
    context: Mapping[str, Any],
    tool_name: str,
    category: str,
    outcome: str,
    *,
    duration_ms: float,
    details: dict[str, Any],
    replayed: bool,
) -> dict[str, Any]:
    """Report a call the chokepoint allowed; returns ``details`` with its code.

    ``replayed`` is a call answered by an earlier step: that step tells it.
    """
    if outcome == "success":
        details.pop("error_code", None)
    else:
        details.setdefault("error_code", _DEFAULT_CODES[outcome])
    if not replayed:
        report_call(
            context,
            tool_name,
            category,
            outcome,
            duration_ms=duration_ms,
            error_code=details.get("error_code"),
        )
    return details


def report_refusal(
    context: Mapping[str, Any], tool_name: str, category: str, exc: BaseException
) -> str:
    """Report a call the chokepoint refused; returns the code for its audit record.

    A call waiting for a reviewer is not a refused one: the run pauses on it, and
    asks again when it resumes.
    """
    code = refusal_code(exc)
    if code != "approval_pending":
        report_call(context, tool_name, category, "refused", error_code=code)
    return code


def note_rejected_call(
    context: Mapping[str, Any],
    tool_name: str,
    error_code: str,
    *,
    category: str = "unknown",
) -> None:
    """Record a call turned down before the chokepoint: nothing else would say so.

    Args:
        context: The gate context.
        tool_name: The name the model wrote; kept only if it reads like a name.
        error_code: ``unknown_tool``, ``invalid_arguments`` or
            ``destructive_not_allowed``.
        category: The tool's autonomy category; an unknown tool has none.
    """
    name = tool_name if _TOOL_NAME.fullmatch(tool_name) else "(unreadable name)"
    report_call(context, name, category, "refused", error_code=error_code)


def _root_of(checkpoint: Any | None) -> tuple[Any | None, str]:
    """The manager of the run ``checkpoint`` (or the ambient one) belongs to.

    Returns:
        The manager, and the path of the scope it was reached through. Nothing for
        a duck-typed manager, which may carry no document to write on.
    """
    from baselith.core.orchestration.checkpoint import Checkpoint
    from baselith.core.orchestration.checkpoint_scope import resolve_checkpoint

    found = resolve_checkpoint(checkpoint)
    root = getattr(found, "root", found)
    if not isinstance(getattr(root, "checkpoint", None), Checkpoint):
        return None, ""
    return root, str(getattr(found, "path", "") or "")


def _note_call(
    checkpoint: Any | None, tool_name: str, category: str, told: Mapping[str, Any]
) -> str | None:
    """Add one call to the run's notes; the run's id, ``None`` outside a run."""
    root, path = _root_of(checkpoint)
    if root is None:
        return None
    run_id = str(root.run_id)
    if getattr(root, "finished", False):
        return run_id
    name = f"{path}/{tool_name}" if path else tool_name
    notes = root.checkpoint.notes
    calls = notes.setdefault("calls", [])
    if told["outcome"] == "refused" and _seen_before(root, calls, name, told):
        return run_id
    if len(calls) >= MAX_NOTED_CALLS:
        notes["calls_dropped"] = int(notes.get("calls_dropped", 0)) + 1
        return run_id
    calls.append({"tool": name, "category": category, "at": time.time(), **told})
    return run_id


def _seen_before(
    root: Any, calls: list[dict[str, Any]], name: str, told: Mapping[str, Any]
) -> bool:
    """Whether an earlier pass of the run already noted this refusal.

    A resumed run replays its turns from the top and is refused the same calls
    again; only refusals beyond those already noted are new.
    """
    passes = root.__dict__
    if "_refusals_noted" not in passes:
        passes["_refusals_noted"] = Counter(
            (call.get("tool"), call.get("error_code"))
            for call in calls
            if call.get("outcome") == "refused"
        )
    earlier: Counter[Any] = passes["_refusals_noted"]
    key = (name, told["error_code"])
    if earlier[key] <= 0:
        return False
    earlier[key] -= 1
    return True


def _publish(run_id: str | None, data: dict[str, Any]) -> None:
    from baselith.core.orchestration.run_events import EventType, publish_run_event

    publish_run_event(run_id, EventType.TOOL_RESULT, data)


# --------------------------------------------------------------------------- #
# References
# --------------------------------------------------------------------------- #


def note_references(
    context: dict[str, Any], kind: str, found: Iterable[tuple[Any, Any]]
) -> None:
    """Record which documents or memories a run was given: ids and scores.

    Args:
        context: The orchestration context. Without a checkpoint on it yet, the
            references wait there for :func:`adopt_references`.
        kind: ``documents``, ``memories`` or ``user_memories``.
        found: ``(id, score)`` pairs, best first; a score may be ``None``.
    """
    entries: list[dict[str, Any]] = []
    for identifier, score in found:
        if len(entries) >= MAX_REFERENCES:
            break
        number = isinstance(score, int | float) and not isinstance(score, bool)
        entries.append(
            {
                "id": str(identifier)[:_MAX_ID_CHARS],
                "score": round(float(score), 4) if number else None,
            }
        )
    if not entries:
        return
    # The ambient run is not asked: while this one opens, that is its caller's.
    checkpoint = context.get("checkpoint")
    root = None if checkpoint is None else _root_of(checkpoint)[0]
    if root is None:
        context.setdefault(_PENDING_REFERENCES, {})[kind] = entries
        return
    root.checkpoint.notes.setdefault("references", {})[kind] = entries


def adopt_references(context: dict[str, Any], manager: Any) -> None:
    """Move references noted before the checkpoint existed onto it."""
    pending = context.pop(_PENDING_REFERENCES, None)
    if pending and manager is not None:
        manager.checkpoint.notes.setdefault("references", {}).update(pending)
