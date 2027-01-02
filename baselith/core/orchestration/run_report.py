"""What happened in a run, read from its checkpoint alone.

:func:`explain_run` answers an operator's four questions about a run: what it did,
how long it took, what it cost and why it stopped. :func:`compare_runs` says where
two runs part. Both are pure functions of a checkpoint.

Neither returns content. The question, the answer, arguments and results stay out,
and so does a failure text that somebody else worded: an upstream error can quote
the prompt, and a handler's message is what it told the user. The code always
says which kind of failure it was.

A run recorded by an earlier release carries no outcome or duration on its steps;
those fields are ``None``, not guessed.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final

from baselith.core.orchestration.call_keys import canonical_arguments, split_scoped_name
from baselith.core.orchestration.checkpoint import (
    STATUS_AWAITING_APPROVAL,
    STATUS_COMPLETED,
    STATUS_FAILED,
    Checkpoint,
)
from baselith.core.orchestration.run_failure import (
    BUDGET_EXCEEDED,
    INPUT_BLOCKED,
    INVALID_REQUEST,
    PROVIDER_UNAVAILABLE,
    RUN_FAILED,
)

__all__ = ["RUN_ERROR_CODES", "compare_runs", "explain_run", "run_error_code"]

#: Codes whose text this framework words, numbers included.
_OWN_TEXT: Final = frozenset(
    {
        BUDGET_EXCEEDED,
        "cancelled",
        "interrupted_by_shutdown",
        "resume_attempts_exhausted",
        "stale",
    }
)
#: Why a run ended without an answer.
RUN_ERROR_CODES: Final = _OWN_TEXT | {
    INPUT_BLOCKED,
    INVALID_REQUEST,
    PROVIDER_UNAVAILABLE,
    RUN_FAILED,
    "checkpoint_conflict",
    "resume_unfinished",
}
#: What ``safe_error_text`` writes: a class name, perhaps an HTTP status.
_TYPE_AND_STATUS: Final = re.compile(r"[A-Za-z_]\w*(?: \(HTTP \d{3}\))?")
_USAGE: Final = ("iterations", "tool_calls", "tokens", "cost_usd", "context_tokens")


def run_error_code(status: str | None, error: str | None) -> str | None:
    """The code leading a recorded failure; ``None`` for a run that did not fail."""
    if status != STATUS_FAILED:
        return None
    code = str(error or "").partition(":")[0].strip()
    return code if code in RUN_ERROR_CODES else RUN_FAILED


def _error_detail(code: str | None, error: str | None) -> str | None:
    """The recorded text, when it cannot be quoting a prompt or an answer."""
    text = str(error or "").partition(":")[2].strip()
    if code is None or not text:
        return None
    return text if code in _OWN_TEXT or _TYPE_AND_STATUS.fullmatch(text) else None


def _duration_ms(checkpoint: Checkpoint) -> float:
    return round(max(0.0, checkpoint.updated_at - checkpoint.created_at) * 1000, 1)


def _line(name: Any, entry: Mapping[str, Any]) -> dict[str, Any]:
    scope, tool = split_scoped_name(str(name or ""))
    return {
        "tool": tool,
        "scope": scope or None,
        "category": entry.get("category"),
        "outcome": entry.get("outcome"),
        "error_code": entry.get("error_code"),
        "duration_ms": entry.get("duration_ms"),
        "at": entry.get("at"),
    }


def _steps(checkpoint: Checkpoint) -> list[dict[str, Any]]:
    """Recorded steps and noted calls, in the order they ended."""
    recorded = [
        {**_line(entry.get("tool"), entry), "recorded": True}
        for entry in checkpoint.trajectory
    ]
    noted = [
        {**_line(entry.get("tool"), entry), "recorded": False}
        for entry in checkpoint.notes.get("calls", ())
    ]
    # Stable: steps of an earlier release have no time and keep their order.
    return sorted(recorded + noted, key=lambda line: line["at"] or 0.0)


def explain_run(checkpoint: Checkpoint) -> dict[str, Any]:
    """Describe a run from its checkpoint, without any of its content.

    Args:
        checkpoint: The run, as the store has it now.

    Returns:
        A JSON-safe mapping. ``steps`` holds model turns, tool calls and
        refusals; ``recorded`` tells the ones a resume replays from the ones it
        would make again.
    """
    code = run_error_code(checkpoint.status, checkpoint.error)
    over = checkpoint.status in (STATUS_COMPLETED, STATUS_FAILED)
    budget = checkpoint.budget or {}
    pending = checkpoint.pending_approval or {}
    return {
        "run_id": checkpoint.run_id,
        "tenant_id": checkpoint.tenant_id or "default",
        "intent": checkpoint.intent,
        "status": checkpoint.status,
        "error_code": code,
        "error_detail": _error_detail(code, checkpoint.error),
        "waiting_for": (
            {"tool": pending.get("tool_name"), "category": pending.get("category")}
            if checkpoint.status == STATUS_AWAITING_APPROVAL and pending
            else None
        ),
        "forked_from": checkpoint.forked_from,
        "started_at": checkpoint.created_at,
        "updated_at": checkpoint.updated_at,
        "ended_at": checkpoint.updated_at if over else None,
        "duration_ms": _duration_ms(checkpoint),
        "usage": {name: budget.get(name) for name in _USAGE},
        "steps": _steps(checkpoint),
        "calls_dropped": int(checkpoint.notes.get("calls_dropped", 0)),
        "references": checkpoint.notes.get("references", {}),
        "resume_attempts": checkpoint.resume_attempts,
        "version": checkpoint.version,
    }


def _first_difference(left: Checkpoint, right: Checkpoint) -> dict[str, Any] | None:
    """The first recorded step at which the two runs part, and in what."""
    longest = max(len(left.trajectory), len(right.trajectory))
    for index in range(longest):
        pair = [
            run.trajectory[index] if index < len(run.trajectory) else None
            for run in (left, right)
        ]
        one, other = pair
        if one is None or other is None:
            reason = "length"
        elif one.get("tool") != other.get("tool"):
            reason = "tool"
        elif canonical_arguments(one.get("args")) != canonical_arguments(
            other.get("args")
        ):
            reason = "arguments"
        elif one.get("outcome") != other.get("outcome"):
            reason = "outcome"
        else:
            continue
        lines = [None if e is None else _line(e.get("tool"), e) for e in pair]
        return {"index": index, "reason": reason, "steps": lines}
    return None


def compare_runs(left: Checkpoint, right: Checkpoint) -> dict[str, Any]:
    """Say where two runs part: each pair reads ``[left, right]``.

    Args:
        left: One run.
        right: The other, often a fork of it or the same question asked again.

    Returns:
        A JSON-safe mapping. Questions, arguments and answers are compared and
        never returned.
    """
    reports = [explain_run(run) for run in (left, right)]

    def both(name: str) -> list[Any]:
        return [report[name] for report in reports]

    return {
        "run_ids": both("run_id"),
        "status": both("status"),
        "error_code": both("error_code"),
        "intent": both("intent"),
        "duration_ms": both("duration_ms"),
        "usage": {
            name: [report["usage"][name] for report in reports] for name in _USAGE
        },
        "steps": [len(report["steps"]) for report in reports],
        "forked_from": both("forked_from"),
        "same_question": left.query == right.query,
        "same_answer": left.answer == right.answer,
        "first_difference": _first_difference(left, right),
    }
