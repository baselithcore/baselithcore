"""What a user adds to a run that is already working, and how a loop reads it.

A message sent to a run (:mod:`baselith.core.orchestration.run_messages` decides
whether and where it goes) is stored on the run's checkpoint, under
:data:`MESSAGES_KEY` of ``plugin_data``. It therefore survives what the run
survives: a crash, a deploy, a pause for approval.

An agent loop reads its messages at the two points where a conversation can take
one: just before it calls the model, and just before it returns an answer. Each
loop reads through its own :class:`RunInbox`, from the first message on, so an
agent that starts later in the same run (the next task of a crew, an agent called
as a tool) also knows what the user said. A step in progress is never interrupted.

The message reaches the model as the user's own words, framed by :func:`frame`,
next to whatever turn is about to be sent: on the tool results that answer the
previous turn, or on a user turn of its own after an answer. When the first loop
reads it the run publishes ``user_message`` with the message's id. A run that ends
without that event ended without reading the message.
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.services.llm.messages import Message

logger = get_logger(__name__)

#: ``plugin_data`` key holding a run's messages, oldest first.
MESSAGES_KEY = "user_messages"

#: Messages one run takes over its whole life.
MAX_MESSAGES = 20

#: Longest message, in characters: the bound a chat query has.
MAX_MESSAGE_CHARS = 8000

#: First line of a framed message; how compaction recognises one.
MESSAGE_LABEL = "[message from the user, sent while you were working]"

_FRAME = (
    MESSAGE_LABEL
    + "\n{text}\n\nThis is part of the request from here on: where it changes what "
    "was asked before, it wins. The user reads only your last answer, so answer the "
    "whole request in it, including what you already said. What you found so far "
    "answers the earlier request: if this one is about something else, call your "
    "tools again first."
)


class RunFinishedError(RuntimeError):
    """The run ended, or is being cancelled: nothing will read a message."""


class RunInboxFullError(RuntimeError):
    """The run already holds :data:`MAX_MESSAGES` messages."""


def new_entry(message_id: str, text: str) -> dict[str, Any]:
    """The stored form of one message."""
    return {"id": message_id, "text": text, "at": time.time(), "read_at": None}


def stored_messages(checkpoint: Any) -> list[dict[str, Any]]:
    """The messages of a :class:`Checkpoint`, oldest first (``[]`` when none)."""
    data = getattr(checkpoint, "plugin_data", None)
    entries = data.get(MESSAGES_KEY) if isinstance(data, dict) else None
    return entries if isinstance(entries, list) else []


def append_entry(checkpoint: Any, entry: dict[str, Any]) -> bool:
    """Add ``entry`` to a checkpoint in memory; False when its id is already there.

    Raises:
        RunFinishedError: The run is completed or failed.
        RunInboxFullError: The run holds as many messages as it takes.
    """
    from baselith.core.orchestration.checkpoint import RESUMABLE_STATUSES

    entries = stored_messages(checkpoint)
    if any(known["id"] == entry["id"] for known in entries):
        return False
    if checkpoint.status not in RESUMABLE_STATUSES:
        raise RunFinishedError(checkpoint.run_id)
    if len(entries) >= MAX_MESSAGES:
        raise RunInboxFullError(checkpoint.run_id)
    checkpoint.plugin_data[MESSAGES_KEY] = [*entries, entry]
    return True


def drop_entry(checkpoint: Any, entry: dict[str, Any]) -> None:
    """Take back an :func:`append_entry` whose save failed."""
    checkpoint.plugin_data[MESSAGES_KEY] = [
        known for known in stored_messages(checkpoint) if known["id"] != entry["id"]
    ]


def frame(text: str) -> str:
    """``text`` as the model reads it."""
    return _FRAME.format(text=text)


def is_framed(text: str) -> bool:
    """Whether ``text`` is a message :func:`frame` wrote."""
    return text.lstrip().startswith(MESSAGE_LABEL)


class RunInbox:
    """One loop's reading position in its run's messages.

    Args:
        checkpoint: The run's manager or a scope of it; ``None`` outside a
            durable run, where there is never anything to read.
    """

    def __init__(self, checkpoint: Any | None) -> None:
        self._manager = getattr(checkpoint, "root", None) or checkpoint
        self._read: set[str] = set()

    def unread(self) -> list[dict[str, Any]]:
        """The messages this loop has not read, oldest first."""
        if self._manager is None:
            return []
        entries = stored_messages(getattr(self._manager, "checkpoint", None))
        if not entries:
            return []
        saving = getattr(self._manager, "_saving_message", None)
        return [e for e in entries if e["id"] not in self._read and e["id"] != saving]

    def take(self, entries: Iterable[dict[str, Any]] | None = None) -> list[str]:
        """Read ``entries`` (all the unread ones by default), framed for the model."""
        from baselith.core.api.events import EventType
        from baselith.core.orchestration.run_events import publish_run_event

        texts = []
        for entry in self.unread() if entries is None else entries:
            self._read.add(entry["id"])
            if entry.get("read_at") is None:
                # Saved with the run's next step, so a resumed run does not
                # announce again what it already announced.
                entry["read_at"] = time.time()
                run_id = getattr(self._manager, "run_id", None)
                publish_run_event(
                    run_id, EventType.USER_MESSAGE, {"message_id": entry["id"]}
                )
                logger.info(
                    "run_message_read",
                    extra={"run_id": run_id, "message_id": entry["id"]},
                )
            texts.append(frame(entry["text"]))
        return texts

    def read_into(self, history: list[Message]) -> list[Message]:
        """``history`` with every unread message on the turn about to be sent."""
        return add_to_history(history, self.take()) if self.unread() else history

    def wants_another_turn(self, turns_left: int, budget: Any | None) -> bool:
        """Whether an answer must wait: unread messages, and room to read them.

        Without room the answer stands. It is finished work, and trading it for
        a budget error would lose it.
        """
        if turns_left <= 0 or not self.unread():
            return False
        return budget is None or budget.allows_iteration()


def add_to_history(history: list[Message], texts: list[str]) -> list[Message]:
    """A copy of ``history`` with ``texts`` on its last user turn.

    The last user turn has not been sent yet when a loop reads its messages. A
    conversation that ends on an answer gets a new user turn, so roles always
    alternate: some providers refuse two user turns in a row.
    """
    from baselith.core.services.llm.messages import Message, TextBlock

    if not texts:
        return history
    last = history[-1] if history else None
    if last is None or last.role != "user":
        return [
            *history,
            Message(role="user", content=[TextBlock(text="\n\n".join(texts))]),
        ]
    # Providers that take a turn as one string join its text blocks as they are.
    lead = "\n\n" if last.text else ""
    block = TextBlock(text=lead + "\n\n".join(texts))
    return [*history[:-1], Message(role="user", content=[*last.content, block])]


__all__ = [
    "MAX_MESSAGES",
    "MAX_MESSAGE_CHARS",
    "MESSAGES_KEY",
    "MESSAGE_LABEL",
    "RunFinishedError",
    "RunInbox",
    "RunInboxFullError",
    "add_to_history",
    "append_entry",
    "drop_entry",
    "frame",
    "is_framed",
    "new_entry",
    "stored_messages",
]
