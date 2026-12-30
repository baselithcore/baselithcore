"""Keep a run going when its conversation no longer fits the model's window.

A provider answers a prompt that is too long with a rejection, and the run used
to end there with everything it had found. The size of a prompt is only
estimated on this side, and a fallback or a smaller model moves the limit, so
the rejection is the one reliable signal. Here the loop answers it: it shortens
the conversation, and sends the turn again only if that made it smaller.

What is cut, in order, until the estimate has halved:

1. the text and tool results of older turns, to a short excerpt
   (:func:`~baselith.core.reasoning.history.compact_message_history`);
2. the same, closer to the end;
3. the middle of the newest tool results, which is what overflows a run whose
   last call returned too much;
4. when none of that helped, everything but the task, to an excerpt: a short
   conversation of long messages.

The task is never cut and no message is ever dropped, so every tool call keeps
its answer. A run that never overflows never comes through here.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final

from baselith.core.observability.logging import get_logger
from baselith.core.reasoning.history import (
    compact_message_history,
    message_token_size,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.services.llm.messages import Message
    from baselith.core.services.llm.tool_calling import LLMResult

logger = get_logger(__name__)

__all__ = ["MAX_SHORTENINGS", "SentHistory", "send_fitting", "shorten_history"]

#: How many times one turn is shortened and sent again. Each pass halves the
#: estimate, so three reach an eighth of what the provider rejected.
MAX_SHORTENINGS: Final[int] = 3

#: A pass that saves less than this share is not worth another request.
_MIN_SAVING: Final[float] = 0.1

#: Shortest a newest tool result is cut to, in characters.
_MIN_RESULT_CHARS: Final[int] = 400


def _size(history: list[Message]) -> int:
    return sum(message_token_size(message) for message in history)


def _cut_newest_results(history: list[Message], target: int) -> list[Message]:
    """Cut the middle out of the tool results of the last two messages.

    Head and tail stay, so the envelope that marks a result as untrusted keeps
    both its ends.
    """
    from baselith.core.orchestration.tool_output import truncate_tool_output
    from baselith.core.services.llm.messages import ToolResultBlock

    share = target / max(_size(history), 1)
    result = list(history)
    for index in range(max(len(result) - 2, 0), len(result)):
        blocks: list[Any] = [
            replace(
                block,
                content=truncate_tool_output(
                    block.content,
                    max(int(len(block.content) * share), _MIN_RESULT_CHARS),
                ),
            )
            if isinstance(block, ToolResultBlock)
            else block
            for block in result[index].content
        ]
        result[index] = replace(result[index], content=blocks)
    return result


def shorten_history(
    history: list[Message], *, protect: frozenset[int] = frozenset({0})
) -> list[Message] | None:
    """``history`` at about half its estimated size, or ``None`` if it cannot be.

    Deterministic: the same conversation is always shortened the same way.

    Args:
        history: Messages, oldest first.
        protect: Positions never cut (the task).

    Returns:
        A new list of the same length, or ``None`` when what is left to cut
        would not make a difference.
    """
    before = _size(history)
    target = before // 2

    def _excerpts(current: list[Message], keep_recent: int) -> list[Message]:
        return compact_message_history(
            current,
            max_tokens=target,
            keep_recent=keep_recent,
            protect_head=0,
            protect=protect,
        )

    shorter = history
    for step in (
        lambda current: _excerpts(current, 4),
        lambda current: _excerpts(current, 2),
        lambda current: _cut_newest_results(current, target),
    ):
        shorter = step(shorter)
        if _size(shorter) <= target:
            return shorter
    enough = before * (1 - _MIN_SAVING)
    if _size(shorter) > enough:
        shorter = _excerpts(shorter, 0)
    return shorter if _size(shorter) <= enough else None


async def send_fitting(
    send: Callable[[list[Message]], Awaitable[LLMResult]],
    history: list[Message],
    *,
    protect: frozenset[int] = frozenset({0}),
) -> tuple[LLMResult, list[Message], int]:
    """Send one turn, shortening the conversation while the provider says it is too long.

    Args:
        send: Makes the model call for a conversation.
        history: The conversation so far.
        protect: Positions never cut (the task).

    Returns:
        ``(result, conversation sent, times it was shortened)``. The second is
        ``history`` itself when the first attempt fit.

    Raises:
        LLMContextOverflowError: It is still too long and nothing is left to cut.
    """
    from baselith.core.services.llm.errors import LLMContextOverflowError

    shortened = 0
    while True:
        try:
            return await send(history), history, shortened
        except LLMContextOverflowError:
            shorter = (
                shorten_history(history, protect=protect)
                if shortened < MAX_SHORTENINGS
                else None
            )
            if shorter is None:
                raise
            shortened += 1
            logger.warning(
                "context_overflow_shortened attempt=%d est_tokens=%d was=%d",
                shortened,
                _size(shorter),
                _size(history),
            )
            history = shorter


class SentHistory:
    """What a loop sends, when that is no longer the whole conversation.

    The loop keeps its full conversation (it is the run's record, and what a
    durable turn is identified by). Once a turn had to be shortened, the turns
    after it are sent on top of the shortened one, so they do not overflow again
    and a provider's prompt cache keeps its prefix.

    Args:
        protect: Positions never cut (the task).
    """

    def __init__(self, protect: frozenset[int]) -> None:
        self._protect = protect
        self._base: list[Message] | None = None
        self._covered = 0

    def _view(self, messages: list[Message]) -> list[Message]:
        if self._base is None:
            return messages
        return [*self._base, *messages[self._covered :]]

    async def send(
        self,
        send: Callable[[list[Message]], Awaitable[LLMResult]],
        messages: list[Message],
    ) -> tuple[LLMResult, int]:
        """Send the turn; the result, and how many times it had to be shortened."""
        result, sent, shortened = await send_fitting(
            send, self._view(messages), protect=self._protect
        )
        if shortened:
            self._base, self._covered = sent, len(messages)
        return result, shortened

    def replay(self, messages: list[Message], shortened: int) -> None:
        """Repeat what :meth:`send` did for a recorded turn, without sending it.

        The turns recorded after it were answered on top of the shortened
        conversation, and a model's signed thinking is only valid there.
        """
        view = self._view(messages)
        for _ in range(shortened):
            view = shorten_history(view, protect=self._protect) or view
        if shortened:
            self._base, self._covered = view, len(messages)
