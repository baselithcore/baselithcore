"""Typed run events: one class per event the server emits.

``stream_run_events`` yields these instead of a bare :class:`RunEvent`, so a
consumer can branch on the class and read named fields::

    for event in client.stream_run_events(run_id):
        match event:
            case ToolCallEvent(tool_name=name):
                print("calling", name)
            case RunFinalEvent(response=answer):
                print(answer)

Every class is a :class:`RunEvent`: ``type``, ``data`` and the rest are as
before. An event type this SDK does not know (a newer server) stays a plain
``RunEvent``, and a field the server did not send reads ``None``.
"""

from __future__ import annotations

from typing import Any

from .models import RunEvent

__all__ = [
    "ApprovalRequestedEvent",
    "RunErrorEvent",
    "RunFinalEvent",
    "RunStartedEvent",
    "ThoughtEvent",
    "ToolCallEvent",
    "ToolResultEvent",
    "UserMessageEvent",
    "typed_run_event",
]


class RunStartedEvent(RunEvent):
    """``run_started``: the run entered execution."""

    @property
    def intent(self) -> str | None:
        """The classified intent."""
        return self.data.get("intent")


class ThoughtEvent(RunEvent):
    """``thought``: a progress note; the text is ``content``."""

    @property
    def loop_attempt(self) -> int | None:
        """The attempt a verification loop just finished, when it sent the note."""
        return self.data.get("loop_attempt")


class ToolCallEvent(RunEvent):
    """``tool_call``: a tool step is about to run. Arguments are never sent."""

    @property
    def tool_name(self) -> str | None:
        """The tool being called."""
        return self.data.get("tool_name")

    @property
    def category(self) -> str | None:
        """The tool's autonomy category."""
        return self.data.get("category")

    @property
    def cursor(self) -> int | None:
        """Position of the step in the run; pairs a call with its result."""
        return self.data.get("cursor")


class ToolResultEvent(ToolCallEvent):
    """``tool_result``: a call ended, or was refused. The result is never sent.

    A refused call, and one made outside a step, has no ``tool_call`` before it
    and no ``cursor``.
    """

    @property
    def replayed(self) -> bool:
        """Whether the result came from the checkpoint instead of a new call."""
        return bool(self.data.get("replayed"))

    @property
    def outcome(self) -> str | None:
        """``success``, ``failure``, ``refused`` or ``unknown``."""
        return self.data.get("outcome")

    @property
    def duration_ms(self) -> float | None:
        """How long the call took."""
        return self.data.get("duration_ms")

    @property
    def error_code(self) -> str | None:
        """Why it did not succeed, from a closed list."""
        return self.data.get("error_code")


class UserMessageEvent(RunEvent):
    """``user_message``: the agent read a message sent with ``message_run``."""

    @property
    def message_id(self) -> str | None:
        """The id ``message_run`` returned. The text is never sent."""
        return self.data.get("message_id")


class ApprovalRequestedEvent(RunEvent):
    """``human``: the run paused for an approval. Ends the stream."""

    @property
    def tool_name(self) -> str | None:
        """The gated tool."""
        return self.data.get("tool_name")

    @property
    def category(self) -> str | None:
        """The gated tool's autonomy category."""
        return self.data.get("category")


class RunFinalEvent(RunEvent):
    """``final``: the run completed. Ends the stream."""

    @property
    def intent(self) -> str | None:
        """The classified intent."""
        return self.data.get("intent")

    @property
    def response(self) -> str | None:
        """The answer, after the output guard."""
        return self.data.get("response")


class RunErrorEvent(RunEvent):
    """``error``: the run failed or was cancelled. Ends the stream."""

    @property
    def error(self) -> str | None:
        """The failure; ``cancelled`` for a run an operator stopped."""
        return self.data.get("error")


_CLASSES: dict[str, type[RunEvent]] = {
    "run_started": RunStartedEvent,
    "thought": ThoughtEvent,
    "tool_call": ToolCallEvent,
    "tool_result": ToolResultEvent,
    "user_message": UserMessageEvent,
    "human": ApprovalRequestedEvent,
    "final": RunFinalEvent,
    "error": RunErrorEvent,
}


def typed_run_event(payload: dict[str, Any]) -> RunEvent:
    """Build the class matching ``payload["type"]``, else a plain ``RunEvent``."""
    kind = payload.get("type")
    cls = _CLASSES.get(kind, RunEvent) if isinstance(kind, str) else RunEvent
    return cls.model_validate(payload)
