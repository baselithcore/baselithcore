"""What a user memory is, and which topics may become one."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

__all__ = [
    "CUTOFF_KEPT_SECONDS",
    "MAX_FACT_CHARS",
    "MAX_MESSAGE_AGE_SECONDS",
    "MEMORY_TOPICS",
    "MemoryStatus",
    "UserMemory",
]

#: Longest fact stored. A fact is one short sentence; anything longer is a
#: summary of the conversation, which is not what this keeps.
MAX_FACT_CHARS: Final = 240

#: A message sent longer ago than this is not learned from: the record that its
#: author has since deleted everything is only kept a little longer.
MAX_MESSAGE_AGE_SECONDS: Final = 86_400.0

#: How long the moment of a user's last "delete all" is kept. Longer than
#: :data:`MAX_MESSAGE_AGE_SECONDS`, so no message can outlive it.
CUTOFF_KEPT_SECONDS: Final = 2 * MAX_MESSAGE_AGE_SECONDS

#: The only topics a memory may have. A closed list, so a topic nobody thought
#: about is not saved.
MEMORY_TOPICS: Final[tuple[str, ...]] = (
    "identity",
    "preference",
    "work",
    "project",
    "skill",
    "interest",
)


@dataclass(frozen=True, slots=True)
class UserMemory:
    """One fact a user stated about themselves.

    Attributes:
        id: Opaque id, unique in the deployment.
        topic: One of :data:`MEMORY_TOPICS`.
        content: The fact, in the user's language.
        created_at: Epoch seconds of the first time the user said it.
        updated_at: Epoch seconds of the last time; the expiry counts from here.
        conversation_id: The conversation it was last learned from, if it had one.
    """

    id: str
    topic: str
    content: str
    created_at: float
    updated_at: float
    conversation_id: str | None = None


@dataclass(frozen=True, slots=True)
class MemoryStatus:
    """Whether memories are kept for one user right now.

    Attributes:
        tenant_enabled: The tenant switched the feature on.
        paused: The user switched it off for themselves.
        restricted: An administrator restricted the use of the user's data, on a
            data-subject request. Apart from ``paused`` so that neither the user
            can lift it nor lifting it undoes the user's own choice.
    """

    tenant_enabled: bool = False
    paused: bool = False
    restricted: bool = False

    @property
    def active(self) -> bool:
        """Whether facts are learned and recalled for this user."""
        return self.tenant_enabled and not (self.paused or self.restricted)
