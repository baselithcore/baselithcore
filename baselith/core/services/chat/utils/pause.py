"""A run that paused for approval or failed, as the chat edge reports it.

The orchestrator answers a durable approval pause with ``error: False``,
``awaiting_approval: True``, the ``run_id`` and the gated ``pending_approval``
(``tool_name``, ``category``). The chat service used to keep only the answer
text, so ``/chat`` returned the pause notice as if it were the assistant's
answer and the run id only inside that sentence. These are the fields that let
a caller tell the two apart.
"""

from __future__ import annotations

from typing import Any

from baselith.core.orchestration.run_failure import result_error_code

__all__ = ["outcome_fields", "pause_fields"]


def pause_fields(result: dict[str, Any]) -> dict[str, Any]:
    """The ``ChatResponse`` fields that tell a paused run from an answer.

    Args:
        result: An orchestrator result.

    Returns:
        ``awaiting_approval``, ``run_id`` and ``pending_approval``, ready to be
        passed to :class:`~baselith.core.models.chat.ChatResponse`.
    """
    pending = result.get("pending_approval")
    run_id = result.get("run_id")
    return {
        "awaiting_approval": bool(result.get("awaiting_approval")),
        "run_id": str(run_id) if run_id is not None else None,
        "pending_approval": dict(pending) if isinstance(pending, dict) else None,
    }


def outcome_fields(result: dict[str, Any]) -> dict[str, Any]:
    """The ``ChatResponse`` fields that say what became of the run.

    Adds to :func:`pause_fields` whether the run failed (``error``) and why
    (``error_code``): the text of a failed run reads like any other answer.

    Args:
        result: An orchestrator result.
    """
    code = result_error_code(result)
    return {**pause_fields(result), "error": code is not None, "error_code": code}
