"""
A2A Core Types

Core data types for the Google A2A (Agent-to-Agent) protocol.
Based on the official A2A specification.
"""

import math
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Union

# =============================================================================
# Role Enum
# =============================================================================


class Role(str, Enum):
    """Message sender role."""

    USER = "user"
    AGENT = "agent"


# =============================================================================
# Task State Enum
# =============================================================================


class TaskState(str, Enum):
    """
    Task lifecycle states per A2A specification (0.3.0).

    States:
        SUBMITTED: Task received, not yet started
        WORKING: Task is actively being processed
        INPUT_REQUIRED: Agent needs additional input from user
        AUTH_REQUIRED: Agent needs the client to authenticate (or step up)
            before it can continue — distinct from ``INPUT_REQUIRED``, which
            asks for task *content*. A peer that cannot tell them apart
            re-prompts a human for data when it should be refreshing a token.
        COMPLETED: Task finished successfully
        CANCELED: Task was canceled by client
        FAILED: Task failed due to an error
        REJECTED: Task was rejected by the agent
        UNKNOWN: The agent cannot determine the state. Deserializing a peer's
            task used to raise ``ValueError`` on this value, so one
            unrecognisable task poisoned the whole exchange.

    ``AUTH_REQUIRED`` and ``UNKNOWN`` are non-terminal: both can still move on
    — the first once credentials arrive, the second once the agent regains
    visibility.
    """

    SUBMITTED = "submitted"
    WORKING = "working"
    INPUT_REQUIRED = "input-required"
    AUTH_REQUIRED = "auth-required"
    COMPLETED = "completed"
    CANCELED = "canceled"
    FAILED = "failed"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


# =============================================================================
# Part Types (Message Components)
# =============================================================================


@dataclass
class FileContent:
    """
    File content for FilePart.

    Can contain either inline data (bytes) or a URI reference.
    """

    name: str
    mimeType: str
    bytes: str | None = None  # Base64-encoded data
    uri: str | None = None  # URI reference

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        data: dict[str, Any] = {
            "name": self.name,
            "mimeType": self.mimeType,
        }
        if self.bytes is not None:
            data["bytes"] = self.bytes
        if self.uri is not None:
            data["uri"] = self.uri
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FileContent":
        """Deserialize from dictionary."""
        return cls(
            name=data["name"],
            mimeType=data["mimeType"],
            bytes=data.get("bytes"),
            uri=data.get("uri"),
        )


@dataclass
class TextPart:
    """Text content part."""

    text: str
    kind: str = field(default="text", init=False)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        return {"kind": self.kind, "text": self.text}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TextPart":
        """Deserialize from dictionary."""
        return cls(text=data["text"])


@dataclass
class FilePart:
    """File content part."""

    file: FileContent
    kind: str = field(default="file", init=False)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        return {"kind": self.kind, "file": self.file.to_dict()}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FilePart":
        """Deserialize from dictionary."""
        return cls(file=FileContent.from_dict(data["file"]))


@dataclass
class DataPart:
    """Structured data part (JSON-like)."""

    data: dict[str, Any]
    kind: str = field(default="data", init=False)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        return {"kind": self.kind, "data": self.data}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DataPart":
        """Deserialize from dictionary."""
        return cls(data=data["data"])


# Union type for all part types
Part = Union[TextPart, FilePart, DataPart]


def part_from_dict(data: dict[str, Any]) -> Part:
    """
    Deserialize a Part from dictionary based on 'kind' field.

    Args:
        data: Dictionary with 'kind' field indicating type

    Returns:
        Appropriate Part subclass instance

    Raises:
        ValueError: If kind is unknown
    """
    kind = data.get("kind")
    if kind == "text":
        return TextPart.from_dict(data)
    elif kind == "file":
        return FilePart.from_dict(data)
    elif kind == "data":
        return DataPart.from_dict(data)
    else:
        raise ValueError(f"Unknown part kind: {kind}")


# =============================================================================
# Message
# =============================================================================


def _optional_str(data: dict[str, Any], key: str) -> str | None:
    """Read an optional string member, rejecting any other type."""
    value = data.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"Message.{key} must be a string")
    return value


def _optional_str_list(data: dict[str, Any], key: str) -> list[str] | None:
    """Read an optional list-of-strings member, rejecting any other shape."""
    value = data.get(key)
    if value is not None and not (
        isinstance(value, list) and all(isinstance(v, str) for v in value)
    ):
        raise ValueError(f"Message.{key} must be a list of strings")
    return None if value is None else list(value)


@dataclass
class Message:
    """
    A2A Message object.

    Represents a single communication turn between client and agent.

    ``taskId`` and ``contextId`` let a peer continue a conversation: a follow-up
    carries the ids of the task and context it belongs to. ``kind`` is always
    ``"message"`` on the wire; a message that arrives without it still loads.
    """

    role: Role
    parts: list[Part]
    messageId: str = field(default_factory=lambda: str(uuid.uuid4()))
    metadata: dict[str, Any] | None = None
    taskId: str | None = None
    contextId: str | None = None
    referenceTaskIds: list[str] | None = None
    extensions: list[str] | None = None
    kind: str = field(default="message", init=False)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        data: dict[str, Any] = {
            "kind": self.kind,
            "role": self.role.value,
            "parts": [p.to_dict() for p in self.parts],
            "messageId": self.messageId,
        }
        if self.metadata is not None:
            data["metadata"] = self.metadata
        for key in ("taskId", "contextId", "referenceTaskIds", "extensions"):
            if getattr(self, key) is not None:
                data[key] = getattr(self, key)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Message":
        """Deserialize; ``ValueError`` on an unknown role, part or id type."""
        return cls(
            role=Role(data["role"]),
            parts=[part_from_dict(p) for p in data.get("parts", [])],
            messageId=data.get("messageId", str(uuid.uuid4())),
            metadata=data.get("metadata"),
            taskId=_optional_str(data, "taskId"),
            contextId=_optional_str(data, "contextId"),
            referenceTaskIds=_optional_str_list(data, "referenceTaskIds"),
            extensions=_optional_str_list(data, "extensions"),
        )

    @classmethod
    def user_message(cls, text: str, **kwargs: Any) -> "Message":
        """Create a simple user text message."""
        return cls(role=Role.USER, parts=[TextPart(text=text)], **kwargs)

    @classmethod
    def agent_message(cls, text: str, **kwargs: Any) -> "Message":
        """Create a simple agent text message."""
        return cls(role=Role.AGENT, parts=[TextPart(text=text)], **kwargs)


# =============================================================================
# Task Status
# =============================================================================


def format_status_timestamp(epoch_seconds: float) -> str:
    """Render epoch seconds as ISO 8601 UTC with milliseconds (``...:00.000Z``)."""
    stamp = datetime.fromtimestamp(epoch_seconds, tz=UTC)
    return stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_status_timestamp(value: Any) -> float:
    """Read a status timestamp as epoch seconds.

    Accepts what the wire has carried: an ISO 8601 string (the specification's
    form; a missing offset means UTC), or epoch seconds as a number or numeric
    string (older BaselithCore peers and rows persisted before the change).

    Raises:
        ValueError: If ``value`` is none of those.
    """
    try:
        if isinstance(value, str):
            try:
                value = float(value)
            except ValueError:
                parsed = datetime.fromisoformat(value)
                value = parsed.replace(tzinfo=parsed.tzinfo or UTC).timestamp()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if math.isfinite(value):
                return float(value)
    except (ValueError, OverflowError, OSError):
        pass
    raise ValueError(f"Invalid TaskStatus timestamp: {str(value)[:64]!r}")


@dataclass
class TaskStatus:
    """
    Current status of a task: state, optional message, and timestamp.

    ``timestamp`` is held as epoch seconds and serialised as the ISO 8601 string
    the specification requires.
    """

    state: TaskState
    message: Message | None = None
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        data: dict[str, Any] = {
            "state": self.state.value,
            "timestamp": format_status_timestamp(self.timestamp),
        }
        if self.message is not None:
            data["message"] = self.message.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskStatus":
        """Deserialize; ``ValueError`` on an unknown state or unreadable timestamp."""
        raw = data.get("timestamp")
        return cls(
            state=TaskState(data["state"]),
            message=Message.from_dict(data["message"]) if data.get("message") else None,
            timestamp=time.time() if raw is None else parse_status_timestamp(raw),
        )


# =============================================================================
# Artifact
# =============================================================================


@dataclass
class Artifact:
    """
    Task output artifact.

    Represents a piece of output generated by the agent.
    """

    artifactId: str
    parts: list[Part]
    name: str | None = None
    description: str | None = None
    metadata: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        data: dict[str, Any] = {
            "artifactId": self.artifactId,
            "parts": [p.to_dict() for p in self.parts],
        }
        if self.name is not None:
            data["name"] = self.name
        if self.description is not None:
            data["description"] = self.description
        if self.metadata is not None:
            data["metadata"] = self.metadata
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Artifact":
        """Deserialize from dictionary."""
        return cls(
            artifactId=data["artifactId"],
            parts=[part_from_dict(p) for p in data.get("parts", [])],
            name=data.get("name"),
            description=data.get("description"),
            metadata=data.get("metadata"),
        )

    @classmethod
    def text_artifact(
        cls,
        text: str,
        name: str | None = None,
        description: str | None = None,
    ) -> "Artifact":
        """Create a simple text artifact."""
        return cls(
            artifactId=str(uuid.uuid4()),
            parts=[TextPart(text=text)],
            name=name,
            description=description,
        )


# =============================================================================
# Task
# =============================================================================


@dataclass
class Task:
    """
    A2A Task object.

    Represents a unit of work being performed by an agent.
    """

    id: str
    status: TaskStatus
    contextId: str | None = None
    artifacts: list[Artifact] = field(default_factory=list)
    history: list[Message] = field(default_factory=list)
    metadata: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        data: dict[str, Any] = {
            "id": self.id,
            "status": self.status.to_dict(),
            "kind": "task",
        }
        if self.contextId is not None:
            data["contextId"] = self.contextId
        if self.artifacts:
            data["artifacts"] = [a.to_dict() for a in self.artifacts]
        if self.history:
            data["history"] = [m.to_dict() for m in self.history]
        if self.metadata is not None:
            data["metadata"] = self.metadata
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Task":
        """Deserialize from dictionary."""
        return cls(
            id=data["id"],
            status=TaskStatus.from_dict(data["status"]),
            contextId=data.get("contextId"),
            artifacts=[Artifact.from_dict(a) for a in data.get("artifacts", [])],
            history=[Message.from_dict(m) for m in data.get("history", [])],
            metadata=data.get("metadata"),
        )

    @classmethod
    def create(
        cls,
        state: TaskState = TaskState.SUBMITTED,
        context_id: str | None = None,
    ) -> "Task":
        """Create a new task with initial state."""
        return cls(
            id=str(uuid.uuid4()),
            status=TaskStatus(state=state),
            contextId=context_id or str(uuid.uuid4()),
        )

    def update_state(
        self,
        state: TaskState,
        message: Message | None = None,
    ) -> None:
        """Update task state with optional message."""
        self.status = TaskStatus(state=state, message=message)

    def add_artifact(self, artifact: Artifact) -> None:
        """Add an artifact to the task."""
        self.artifacts.append(artifact)

    def add_message(self, message: Message) -> None:
        """Add a message to the task history."""
        self.history.append(message)

    @property
    def is_terminal(self) -> bool:
        """Check if task is in a terminal state."""
        return self.status.state in (
            TaskState.COMPLETED,
            TaskState.CANCELED,
            TaskState.FAILED,
            TaskState.REJECTED,
        )
