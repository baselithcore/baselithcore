"""How the typed agent's loop takes in what its user adds mid-run.

The reading position is :class:`~baselith.core.orchestration.run_inbox.RunInbox`.
What this module adds is *replay*: under a checkpoint each model turn is a recorded
step keyed by the conversation sent for it
(:mod:`baselith.core.agent._durable_turns`), so a resumed pass must put every
message back on the turn that first carried it. Put earlier or later, the
conversation differs from the recorded one, the record misses, and the run pays
for the turn, and every turn after it, again.

Nothing extra is recorded for that: the turns themselves say it. The pass looks
for the number of messages that lands on a recorded turn (none included). When no
number does, the turn was never made, and it takes them all.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from baselith.core.agent._durable_turns import LLM_TURN_STEP
from baselith.core.orchestration.checkpoint_scope import resolve_checkpoint
from baselith.core.orchestration.run_inbox import (
    RunInbox,
    add_to_history,
    frame,
)
from baselith.core.services.llm.messages import Message

__all__ = ["TurnMessages"]

#: The recorded step's arguments for a turn index and the conversation it sends.
TurnIdentity = Callable[[int, list[Message]], dict[str, Any]]


class TurnMessages:
    """The run's messages as one :meth:`Agent.run` meets them.

    Args:
        checkpoint: The agent's own checkpoint, ``None`` when its turns are not
            recorded. The messages come from the ambient run even then.
    """

    def __init__(self, checkpoint: Any | None) -> None:
        self._inbox = RunInbox(resolve_checkpoint(checkpoint))
        self._recorded = getattr(checkpoint, "is_recorded", None)
        #: Whether the last turn reached the model instead of being replayed.
        self.live = False

    def went_live(self) -> None:
        """Note that the turn is going to the model."""
        self.live = True

    def _replayed_count(
        self, turn: int, messages: list[Message], identity: TurnIdentity
    ) -> int | None:
        """How many unread messages the recorded ``turn`` carried, if recorded."""
        if self._recorded is None:
            return None
        texts = [frame(entry["text"]) for entry in self._inbox.unread()]
        for count in range(len(texts) + 1):
            sent = add_to_history(messages, texts[:count])
            if self._recorded(LLM_TURN_STEP, identity(turn, sent)) is True:
                return count
        return None

    def read(
        self, turn: int, messages: list[Message], identity: TurnIdentity
    ) -> list[Message]:
        """The conversation to send for ``turn`` (0-based)."""
        self.live = False
        unread = self._inbox.unread()
        if not unread:
            return messages
        count = self._replayed_count(turn, messages, identity)
        return add_to_history(messages, self._inbox.take(unread[:count]))

    def outstanding(
        self,
        turn: int,
        messages: list[Message],
        identity: TurnIdentity,
        *,
        turns_left: int,
        budget: Any | None,
    ) -> bool:
        """Whether the answer just given must wait for another turn.

        ``turn`` is that next turn. A replayed answer is reopened only if the
        original pass reopened it: other work may have been built on it since.
        """
        if not self._inbox.wants_another_turn(turns_left, budget):
            return False
        return self.live or bool(self._replayed_count(turn, messages, identity))
