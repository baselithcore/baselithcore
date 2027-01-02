"""
API Event Models.

Defines the standard event protocol for Agentic UI communication.

Replicas of two releases share one Redis while a deployment rolls, so an event
can reach a process that does not know its type. :func:`decode_event` reads it as
a :class:`ForwardedEvent`, which is passed on and never interpreted. What may
change without raising :data:`EVENT_SCHEMA_VERSION` is in the orchestration page
of the documentation ("Versions of the event format").
"""

from datetime import UTC, datetime
from enum import Enum
from typing import Annotated, Any, Final
from uuid import uuid4

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
)

#: Version of the event format this release writes.
EVENT_SCHEMA_VERSION: Final = 1

#: Largest event of an unknown type that is passed on, in bytes.
MAX_FORWARDED_EVENT_BYTES: Final = 65_536


class EventType(str, Enum):
    """Types of events in the standard agent stream."""

    RUN_STARTED = "run_started"  # Agent-loop run entered execution
    THOUGHT = "thought"  # Reasoning step (Chain of Thought)
    TOOL_CALL = "tool_call"  # System calling a tool
    TOOL_RESULT = "tool_result"  # Result of a tool call
    MEMORY = "memory"  # Memory update (stored/recalled)
    USER_MESSAGE = "user_message"  # The agent read a message its user sent mid-run
    HUMAN_REQUEST = "human"  # Request for human intervention
    RESPONSE_CHUNK = "chunk"  # Streaming text chunk
    RESPONSE_FINAL = "final"  # Final complete response
    ERROR = "error"  # System error


class AgentEvent(BaseModel):
    """
    Standard event for the Agentic UI Protocol.

    Compatible with SSE (Server-Sent Events) or WebSocket frames.
    """

    type: EventType
    content: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    agent_id: str = "system"
    id: str = Field(default_factory=lambda: str(uuid4()))
    timestamp: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    #: An event written before the field existed is of version 1.
    schema_version: int = Field(default=EVENT_SCHEMA_VERSION, ge=1)

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        return self.model_dump()


class UnknownEventType(str):
    """A type this release does not know. It equals no :class:`EventType`."""

    @property
    def value(self) -> str:
        """The name on the wire, read as on an ``EventType`` member."""
        return str(self)


class ForwardedEvent(AgentEvent):
    """An event of a type a newer release added, as it arrived.

    It reads like any ``AgentEvent`` and matches no known type, so it never ends
    a run's stream. Its type and id are written into SSE lines, hence the limits
    on what they may hold.
    """

    # Fields a newer release added are passed on too.
    model_config = ConfigDict(extra="allow")

    type: Annotated[  # type: ignore[assignment]
        str,
        StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{0,63}\z"),
        AfterValidator(UnknownEventType),
    ]
    id: str = Field(pattern=r"^[\x21-\x7e]{1,128}\z")


def decode_event(wire: str | bytes) -> AgentEvent:
    """Read a serialized event, including one of a type this release lacks.

    Args:
        wire: The JSON of one event.

    Returns:
        The event; a :class:`ForwardedEvent` when only its type is unknown.

    Raises:
        ValueError: It is malformed, or of an unknown type and larger than
            :data:`MAX_FORWARDED_EVENT_BYTES`.
    """
    try:
        return AgentEvent.model_validate_json(wire)
    except ValidationError as exc:
        # An unknown type excuses nothing else that is wrong with the event.
        if [(e["loc"], e["type"]) for e in exc.errors()] != [(("type",), "enum")]:
            raise
    size = len(wire.encode()) if isinstance(wire, str) else len(wire)
    if size > MAX_FORWARDED_EVENT_BYTES:
        raise ValueError(f"event of an unknown type is too large ({size} bytes)")
    return ForwardedEvent.model_validate_json(wire)
