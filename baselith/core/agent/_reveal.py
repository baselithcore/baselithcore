"""Recording what a tool reveals, so a resumed run reveals it again.

``Agent.reveal_tools`` changes which tool specs the *next* model turn is
offered, and a durable model turn is keyed by the specs it was offered
(:func:`~baselith.core.agent._durable_turns.turn_identity`). A resumed pass
replays a recorded tool call without running its body, so a reveal made by
that body never happened again: the following turn was offered a different set
of tools, missed its recorded answer and paid the model again, or diverged.

The fix makes a reveal part of the record of the call that made it. While a
checkpointed call runs, :func:`capture_reveals` collects the names its body
reveals; the loop stores them beside the call's observation and, when it
replays that step, reveals them again before the next turn is built. Nothing is
recorded without a checkpoint or when nothing was revealed, so the stored shape
of every other step is unchanged.

The capture is bound to one agent: a nested agent that reveals its own tools
inside a call of its parent must not leak those names into the parent's
record.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

__all__ = ["capture_reveals", "note_reveal"]


class _Capture:
    """The names one agent revealed while one call ran."""

    __slots__ = ("names", "owner")

    def __init__(self, owner: Any) -> None:
        self.owner = owner
        self.names: list[str] = []


_CAPTURE: ContextVar[_Capture | None] = ContextVar(
    "baselith_agent_reveal_capture", default=None
)


@contextmanager
def capture_reveals(agent: Any) -> Iterator[list[str]]:
    """Collect the tool names ``agent`` reveals while the block runs.

    A contextvar, so it follows the call into the tool pool's worker thread
    (the context is copied across the hop) and stays local to the task that
    bound it: overlapped calls of one turn each collect their own.

    Args:
        agent: The agent whose ``reveal_tools`` is being recorded.

    Yields:
        The list the names are appended to, in the order they were revealed.
    """
    capture = _Capture(agent)
    token = _CAPTURE.set(capture)
    try:
        yield capture.names
    finally:
        _CAPTURE.reset(token)


def note_reveal(agent: Any, names: Iterable[str]) -> None:
    """Record ``names`` as revealed by ``agent``, when a capture of it is active.

    Args:
        agent: The agent that revealed them.
        names: The names newly advertised.
    """
    capture = _CAPTURE.get()
    if capture is not None and capture.owner is agent:
        capture.names.extend(names)
