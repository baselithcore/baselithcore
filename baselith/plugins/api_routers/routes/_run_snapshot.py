"""The outcome of a run that is no longer executing, as one run event.

A client that attaches to ``GET /runs/{run_id}/events`` after the run reached its
end (or paused for a reviewer) has nothing left to wait for, and the log of recent
progress keeps no outcome on purpose. The checkpoint still knows how the run ended, so
this module rebuilds that outcome as the event the live stream would have
ended on, in the stream's own vocabulary:

========================  ==========================================
Checkpoint status         Event
========================  ==========================================
``completed``             ``final`` ``{intent, response}``
``failed``                ``error`` ``{error}`` (a cancelled run
                          reads ``error: cancelled``)
``awaiting_approval``     ``human`` ``{tool_name, category}``
``running``               none: the run is live, the caller tails it
``not_started``           none: a fork; the caller tails it from the
                          moment someone resumes it
========================  ==========================================

The rebuilt event carries ``replayed_from_checkpoint: true`` and a
deterministic id (``synthetic:<run_id>:<status>``) so a client can tell it from
a live frame and de-duplicate it. The feed replaces that id with the live event's
own when the log still knows it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from baselith.core.api.events import AgentEvent, EventType

#: ``data`` flag marking an event rebuilt from the checkpoint, not a live one.
REPLAYED_FROM_CHECKPOINT = "replayed_from_checkpoint"


def _timestamp(checkpoint: Any) -> dict[str, str]:
    """When the run reached this state (the checkpoint's last write)."""
    updated = getattr(checkpoint, "updated_at", None)
    if not isinstance(updated, int | float) or updated <= 0:
        return {}
    return {"timestamp": datetime.fromtimestamp(updated, UTC).isoformat()}


async def _guarded_answer(checkpoint: Any) -> Any:
    """The recorded answer, through the output guard again.

    ``process()`` guards an answer before recording it, but a checkpoint
    written by an earlier release holds the raw text: whatever leaves through
    this stream leaves through the guard, like the original response did.
    """
    from baselith.core.orchestration.guard_pipeline import guard_output_async

    guarded = await guard_output_async(
        {
            "response": checkpoint.answer if checkpoint.answer is not None else "",
            "intent": checkpoint.intent,
            "run_id": checkpoint.run_id,
        }
    )
    return guarded.get("response", "")


async def snapshot_event(checkpoint: Any) -> AgentEvent | None:
    """The terminal event of a run that is not executing, or ``None`` if it is.

    Args:
        checkpoint: The run's stored checkpoint.

    Returns:
        The event to emit before closing the stream, or ``None`` for a run
        still to end (``running``, ``not_started``), which the caller tails live.
    """
    from baselith.core.orchestration.checkpoint import (
        STATUS_AWAITING_APPROVAL,
        STATUS_COMPLETED,
        STATUS_FAILED,
    )

    status = checkpoint.status
    data: dict[str, Any] = {
        "run_id": checkpoint.run_id,
        REPLAYED_FROM_CHECKPOINT: True,
    }
    if status == STATUS_COMPLETED:
        event_type = EventType.RESPONSE_FINAL
        data["intent"] = checkpoint.intent
        data["response"] = await _guarded_answer(checkpoint)
    elif status == STATUS_FAILED:
        event_type = EventType.ERROR
        data["error"] = checkpoint.error or "failed"
    elif status == STATUS_AWAITING_APPROVAL:
        pending = checkpoint.pending_approval or {}
        event_type = EventType.HUMAN_REQUEST
        data["tool_name"] = pending.get("tool_name")
        data["category"] = pending.get("category")
    else:
        return None
    return AgentEvent(
        type=event_type,
        data=data,
        id=f"synthetic:{checkpoint.run_id}:{status}",
        **_timestamp(checkpoint),
    )


__all__ = ["REPLAYED_FROM_CHECKPOINT", "snapshot_event"]
