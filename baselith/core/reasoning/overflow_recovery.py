"""Keep a run going when its conversation no longer fits the model's window.

A provider answers a prompt that is too long with a rejection, and the run used
to end there with everything it had found. The size of a prompt is only
estimated on this side, and a fallback or a smaller model moves the limit, so
the rejection is the one reliable signal. Here the caller answers it: it shortens
what it sends, and sends it again only if that made it smaller.

:func:`send_shortening` is that rule for any request, and :class:`OverflowRetry`
the same for a stream. :func:`send_fitting` applies it to a conversation, and
:class:`SentHistory` to the turns of a whole run. What is cut from a conversation,
in order, until the estimate has halved:

1. the assistant's text and the tool results of older turns, to a short excerpt
   (:func:`~baselith.core.reasoning.history.compact_message_history`);
2. the same, closer to the end;
3. the middle of the newest tool results, which is what overflows a run whose
   last call returned too much.

When that saved next to nothing, the same as 1 down to the last message, and only
then, when even that did not help, the middle of what the user wrote in other
turns. An instruction can be lost there, so it is never done silently: the model
reads :data:`USER_TEXT_CUT` in its place and the run's result says so
(:class:`HistoryCuts`).

The task is never cut and no message is ever dropped, so every tool call keeps
its answer. A run that never overflows never comes through here.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final, NamedTuple, TypeGuard

from baselith.core.observability.logging import get_logger
from baselith.core.reasoning.history import (
    compact_message_history,
    is_user_text,
    message_token_size,
    strip_thinking,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from _typeshed import DataclassInstance

    from baselith.core.services.llm.messages import ContentBlock, Message

logger = get_logger(__name__)

__all__ = [
    "MAX_SHORTENINGS",
    "MIN_SAVING",
    "USER_TEXT_CUT",
    "Fitted",
    "HistoryCuts",
    "OverflowRetry",
    "SentHistory",
    "send_fitting",
    "send_shortening",
    "shorten_history",
]

#: How many times one request is shortened and sent again. Each pass aims at half
#: the estimate, so three can reach an eighth of what the provider rejected.
MAX_SHORTENINGS: Final[int] = 3

#: A pass that saves less than this share is not worth another request.
MIN_SAVING: Final[float] = 0.1

#: Shortest a newest tool result, or a message of the user, is cut to (characters).
_MIN_CUT_CHARS: Final[int] = 400

_RESULT_CUT: Final = "\n… [truncated to fit the model] …\n"

#: What the model reads where a message of the user was cut.
USER_TEXT_CUT: Final = (
    "\n[Part of this message is missing: it was left out because the conversation "
    "no longer fits. It may have held instructions that still apply. Before an "
    "action it could have ruled out, ask the user to confirm.]\n"
)

#: Which rules shortened a recorded turn. Raise it when :func:`shorten_history`
#: gives another text for the same conversation (see :meth:`SentHistory.replay`).
_RULES: Final[int] = 2


def _size(history: list[Message]) -> int:
    return sum(message_token_size(message) for message in history)


def _both_ends(text: str, chars: int, marker: str) -> str:
    """``text`` cut to about ``chars``, two thirds of them from its start."""
    from baselith.core.orchestration.tool_output import cut_enveloped

    limit = max(chars, _MIN_CUT_CHARS)
    tail = limit // 3
    return cut_enveloped(text, head=limit - tail, tail=tail, marker=marker)


def _cut_newest_results(history: list[Message], target: int) -> list[Message]:
    """Cut the middle out of the tool results of the last two messages."""
    from baselith.core.services.llm.messages import ToolResultBlock

    share = target / max(_size(history), 1)
    result = list(history)
    for index in range(max(len(result) - 2, 0), len(result)):
        blocks: list[Any] = [
            replace(
                block,
                content=_both_ends(
                    block.content, int(len(block.content) * share), _RESULT_CUT
                ),
            )
            if isinstance(block, ToolResultBlock)
            else block
            for block in result[index].content
        ]
        result[index] = replace(result[index], content=blocks)
    return result


def _cut_user_text(
    history: list[Message], target: int, protect: frozenset[int]
) -> list[Message]:
    """Cut the middle out of what the user wrote in turns other than the task.

    A message sent while the run was working is part of the task: left alone.
    """
    from baselith.core.orchestration.run_inbox import is_framed
    from baselith.core.services.llm.messages import TextBlock
    from baselith.core.utils.tokens import estimate_tokens

    def _may_cut(block: ContentBlock, index: int) -> TypeGuard[TextBlock]:
        return (
            index not in protect
            and isinstance(block, TextBlock)
            and is_user_text(history[index], block.text)
            and not is_framed(block.text)
        )

    size = sum(
        estimate_tokens(block.text)
        for index, message in enumerate(history)
        for block in message.content
        if _may_cut(block, index)
    )
    share = max(target - (_size(history) - size), 0) / max(size, 1)
    result = list(history)
    first_changed: int | None = None
    for index, message in enumerate(history):
        blocks: list[Any] = [
            replace(
                block,
                text=_both_ends(
                    block.text, int(len(block.text) * share), USER_TEXT_CUT
                ),
            )
            if _may_cut(block, index)
            else block
            for block in message.content
        ]
        if blocks != list(message.content):
            result[index] = replace(message, content=blocks)
            first_changed = index if first_changed is None else first_changed
    if first_changed is None:
        return history
    # Later thinking was signed over the text just cut.
    return strip_thinking(result, start=first_changed)


def _user_text_differs(before: list[Message], after: list[Message]) -> bool:
    """Whether a turn of the user lost text between two forms of a conversation."""
    return any(
        old.text != new.text and is_user_text(old, old.text)
        for old, new in zip(before, after, strict=True)
    )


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
    enough = before * (1 - MIN_SAVING)
    if _size(shorter) > enough:
        shorter = _excerpts(shorter, 0)
    if _size(shorter) > enough:
        shorter = _cut_user_text(shorter, target, protect)
    return shorter if _size(shorter) <= enough else None


class OverflowRetry[T]:
    """A request, and what to send instead each time it is refused as too long.

    Args:
        request: What is sent first.
        shorten: A smaller form of a request, or ``None`` when there is none.
    """

    def __init__(self, request: T, shorten: Callable[[T], T | None]) -> None:
        self.request = request
        self.times = 0
        self._shorten = shorten

    def shorten(self, refusal: Exception) -> None:
        """Make :attr:`request` smaller.

        Raises:
            Exception: ``refusal`` itself, when it was shortened
                :data:`MAX_SHORTENINGS` times or nothing is left to cut.
        """
        shorter = self._shorten(self.request) if self.times < MAX_SHORTENINGS else None
        if shorter is None:
            raise refusal
        self.times += 1
        self.request = shorter


async def send_shortening[T, R](
    send: Callable[[T], Awaitable[R]], request: T, shorten: Callable[[T], T | None]
) -> tuple[R, T, int]:
    """Send ``request``, shortening it while the provider says it is too long.

    Args:
        send: Makes the model call for a request.
        request: What to send first.
        shorten: A smaller form of a request, or ``None`` when there is none.

    Returns:
        ``(result, request answered, times it was shortened)``.

    Raises:
        LLMContextOverflowError: It is still too long and nothing is left to cut.
    """
    from baselith.core.services.llm.errors import LLMContextOverflowError

    retry = OverflowRetry(request, shorten)
    while True:
        try:
            return await send(retry.request), retry.request, retry.times
        except LLMContextOverflowError as refusal:
            retry.shorten(refusal)


class Fitted[R](NamedTuple):
    """A turn that was answered, and what it took to fit the model.

    Attributes:
        result: The model's answer.
        history: The conversation it answered: the one given, when it fit.
        shortened: Times the conversation was shortened.
        user_text_cut: Whether something the user wrote was left out.
    """

    result: R
    history: list[Message]
    shortened: int
    user_text_cut: bool


async def send_fitting[R](
    send: Callable[[list[Message]], Awaitable[R]],
    history: list[Message],
    *,
    protect: frozenset[int] = frozenset({0}),
) -> Fitted[R]:
    """Send one turn, shortening the conversation while it is too long.

    Args:
        send: Makes the model call for a conversation.
        history: The conversation so far.
        protect: Positions never cut (the task).

    Raises:
        LLMContextOverflowError: It is still too long and nothing is left to cut.
    """

    def _shorter(current: list[Message]) -> list[Message] | None:
        shorter = shorten_history(current, protect=protect)
        if shorter is not None:
            logger.warning(
                "context_overflow_shortened est_tokens=%d was=%d user_text_cut=%s",
                _size(shorter),
                _size(current),
                _user_text_differs(current, shorter),
            )
        return shorter

    result, sent, shortened = await send_shortening(send, history, _shorter)
    return Fitted(result, sent, shortened, _user_text_differs(history, sent))


@dataclass
class HistoryCuts:
    """What one run's conversation lost to fit the model."""

    history_shortened: int = 0
    user_text_cut: bool = False

    def add(self, shortened: int, user_text_cut: bool) -> None:
        """Count one turn."""
        self.history_shortened += shortened
        self.user_text_cut = self.user_text_cut or user_text_cut

    def onto[D: DataclassInstance](self, result: D) -> D:
        """``result``, a run's outcome with these two fields, saying it."""
        if not self.history_shortened:
            return result
        return replace(
            result,
            history_shortened=self.history_shortened,
            user_text_cut=self.user_text_cut,
        )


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
        self.cuts = HistoryCuts()
        self._protect = protect
        self._base: list[Message] | None = None
        self._covered = 0
        self._drop_thinking = False

    def _view(self, messages: list[Message]) -> list[Message]:
        if self._base is None:
            return messages
        view = [*self._base, *messages[self._covered :]]
        return strip_thinking(view) if self._drop_thinking else view

    async def send[R](
        self,
        send: Callable[[list[Message]], Awaitable[R]],
        messages: list[Message],
    ) -> tuple[R, dict[str, Any]]:
        """Send the turn; the result, and what to record about its shortening."""
        sent = await send_fitting(send, self._view(messages), protect=self._protect)
        if not sent.shortened:
            return sent.result, {}
        self._base, self._covered = sent.history, len(messages)
        self.cuts.add(sent.shortened, sent.user_text_cut)
        return sent.result, {
            "shortened": sent.shortened,
            "shortening_rules": _RULES,
            "user_text_cut": sent.user_text_cut,
        }

    def replay(self, messages: list[Message], recorded: Mapping[str, Any]) -> None:
        """Repeat what :meth:`send` did for a recorded turn, without sending it.

        The turns recorded after it were answered on top of the shortened
        conversation, and a model's signed thinking is only valid there. A turn
        recorded under other rules was shortened to another text, which cannot be
        rebuilt: from there on the thinking is left out.
        """
        shortened = int(recorded.get("shortened") or 0)
        if not shortened:
            return
        before = view = self._view(messages)
        for _ in range(shortened):
            view = shorten_history(view, protect=self._protect) or view
        if recorded.get("shortening_rules") != _RULES:
            self._drop_thinking = True
        self._base, self._covered = view, len(messages)
        self.cuts.add(shortened, _user_text_differs(before, view))
