"""Deterministic history compaction for agent loops.

A ReAct-style loop appends every thought/action/observation to its
conversation history, so a long run's prompt grows unbounded — cost and
latency rise linearly per iteration and the run eventually overflows the
model's context window. This module bounds that growth **deterministically**
(no extra LLM call, no added cost or prompt-injection surface): when the
history exceeds a token budget, the oldest entries are collapsed to short
head-excerpts while the most recent ``keep_recent`` entries stay intact —
the model keeps its working set, the tail keeps only enough to preserve
narrative continuity.

Budget: ``BASELITH_REACT_HISTORY_MAX_TOKENS`` (default 8000; ``0`` disables
compaction entirely).

Low-water mark: ``BASELITH_REACT_HISTORY_LOW_WATER`` (default ``1.0``). A pass
that only trims back to the budget trims a little more on every following
turn, so the point where the history was rewritten moves each time, and with
it everything a provider's prompt cache held beyond that point. Below ``1.0``
a pass trims to that fraction of the budget instead, and the turns that follow
append to an unchanged prefix until the budget is reached again.
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.run_inbox import is_framed
from baselith.core.utils.tokens import estimate_tokens

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.services.llm.messages import Message

logger = get_logger(__name__)

_DEFAULT_MAX_TOKENS = 8000
_COMPACT_HEAD_CHARS = 160
_COMPACT_MARKER = "[compacted]"


def history_token_budget() -> int:
    """Token budget for loop history (0 disables compaction)."""
    raw = os.getenv("BASELITH_REACT_HISTORY_MAX_TOKENS", str(_DEFAULT_MAX_TOKENS))
    try:
        return max(int(raw), 0)
    except ValueError:
        return _DEFAULT_MAX_TOKENS


def history_low_water() -> float:
    """Fraction of the budget a compaction pass trims down to (``1.0``: the budget)."""
    try:
        value = float(os.getenv("BASELITH_REACT_HISTORY_LOW_WATER", "1.0"))
    except ValueError:
        return 1.0
    # NaN fails both comparisons; a mark above the budget would never trim.
    return value if 0.0 < value <= 1.0 else 1.0


def _trim_target(budget: int) -> int:
    """Where a pass that found the history over ``budget`` stops trimming."""
    return int(budget * history_low_water())


def _compact_entry(text: str) -> str:
    """Collapse one history entry to a short head excerpt.

    An untrusted envelope the excerpt ends in is closed again, so the turns
    after it do not read as tool output.
    """
    from baselith.core.orchestration.tool_output import cut_enveloped

    shorter = f"{_COMPACT_MARKER} {cut_enveloped(text, head=_COMPACT_HEAD_CHARS)}"
    return shorter if len(shorter) < len(text) else text


def compact_history(
    entries: list[str],
    max_tokens: int | None = None,
    *,
    keep_recent: int = 4,
) -> list[str]:
    """Bound *entries* to *max_tokens*, compacting oldest-first.

    The last ``keep_recent`` entries are never compacted (the model's working
    set); older entries are collapsed one at a time, oldest first, until the
    estimated total fits the budget. Idempotent — already-compacted entries
    are skipped. Returns a new list; the input is not mutated.

    Args:
        entries: Ordered history lines (oldest first).
        max_tokens: Token budget; defaults to ``history_token_budget()``.
            ``0`` (or negative) disables compaction.
        keep_recent: Number of newest entries always kept intact.
    """
    budget = history_token_budget() if max_tokens is None else max_tokens
    if budget <= 0 or not entries:
        return list(entries)

    result = list(entries)
    total = sum(estimate_tokens(entry) for entry in result)
    if total <= budget:
        return result
    target = _trim_target(budget)

    compacted = 0
    cutoff = max(len(result) - keep_recent, 0)
    for index in range(cutoff):
        if total <= target:
            break
        entry = result[index]
        if entry.startswith(_COMPACT_MARKER):
            continue
        replacement = _compact_entry(entry)
        if replacement == entry:
            continue
        total -= estimate_tokens(entry) - estimate_tokens(replacement)
        result[index] = replacement
        compacted += 1

    if compacted:
        logger.debug(
            "react_history_compacted entries=%d budget=%d est_tokens=%d",
            compacted,
            budget,
            total,
        )
    return result


def compact_messages(
    messages: list[dict[str, str]],
    max_tokens: int | None = None,
    *,
    keep_recent: int = 4,
) -> list[dict[str, str]]:
    """Message-list variant of :func:`compact_history`.

    The ``system`` message and the first user turn (the task itself) are
    never compacted, nor is a message the user sent while the run was working;
    the newest ``keep_recent`` messages stay intact. Returns
    a new list with copied (never shared-mutated) message dicts.
    """
    budget = history_token_budget() if max_tokens is None else max_tokens
    if budget <= 0 or not messages:
        return list(messages)

    result = [dict(message) for message in messages]
    total = sum(estimate_tokens(m.get("content", "")) for m in result)
    if total <= budget:
        return result
    target = _trim_target(budget)

    first_user_seen = False
    cutoff = max(len(result) - keep_recent, 0)
    for index in range(cutoff):
        if total <= target:
            break
        message = result[index]
        role = message.get("role", "user")
        if role == "system":
            continue
        if role == "user" and not first_user_seen:
            first_user_seen = True  # the original task — always intact
            continue
        content = message.get("content", "")
        if content.startswith(_COMPACT_MARKER) or is_framed(content):
            continue
        replacement = _compact_entry(content)
        if replacement == content:
            continue
        total -= estimate_tokens(content) - estimate_tokens(replacement)
        message["content"] = replacement
    return result


def _shorten(block: Any, field: str, text: str) -> tuple[Any, int]:
    """Collapse one block's text, returning the block and the tokens saved.

    Idempotent, which :func:`compact_history` gets for free by checking the
    marker on the whole entry: a block already carrying ``[compacted]`` is
    left exactly as it is. Without that check a long run compacts the same
    block on every pass, stacking a second marker and eating twelve more
    characters of real content each time.

    Args:
        block: The block to shorten.
        field: Name of its text attribute.
        text: Its current value.

    Returns:
        ``(block, tokens_saved)`` — the original object when nothing changed.
    """
    from dataclasses import replace

    if text.startswith(_COMPACT_MARKER):
        return block, 0
    shorter = _compact_entry(text)
    if shorter == text:
        return block, 0
    saved = estimate_tokens(text) - estimate_tokens(shorter)
    if saved <= 0:
        return block, 0
    return replace(block, **{field: shorter}), saved


#: Stands in for a turn whose only content was thinking, so stripping it never
#: leaves an empty message (which every provider rejects).
_THINKING_OMITTED = "[thinking omitted]"


def strip_thinking(history: list[Message], start: int = 0) -> list[Message]:
    """Drop every thinking block from ``history[start:]``.

    A thinking block's signature binds every message before it. Once an
    earlier turn is rewritten, each later thinking block is invalid, and
    current model families reject the request. Removing a *trailing* run of
    thinking blocks — all of them from one point onward — is one of the edits
    that stays valid, and is the documented recovery. ``ThinkingBlock`` carries
    both ``thinking`` and ``redacted_thinking`` payloads, so both go.

    Text, tool-use and tool-result blocks are kept in order, so every pairing
    survives. A turn that held only thinking keeps a short placeholder text
    block instead of becoming empty.

    Args:
        history: Messages, oldest first.
        start: Index of the first message to strip; earlier ones are shared
            as they are.

    Returns:
        A new list. Messages that held no thinking block are the same objects;
        the input and its messages are not mutated.
    """
    from dataclasses import replace

    from baselith.core.services.llm.messages import TextBlock, ThinkingBlock

    result = list(history)
    for index in range(max(start, 0), len(result)):
        message = result[index]
        if not any(isinstance(b, ThinkingBlock) for b in message.content):
            continue
        kept: list[Any] = [
            b for b in message.content if not isinstance(b, ThinkingBlock)
        ]
        if not kept:
            kept = [TextBlock(text=_THINKING_OMITTED)]
        result[index] = replace(message, content=kept)
    return result


def is_user_text(message: Message, text: str) -> bool:
    """Whether ``text``, a text block of ``message``, is the user's own words.

    Every text of a user turn is, except the summary of older turns
    (:mod:`baselith.core.reasoning.history_summary`), which is sent as one, whole
    or already shortened.
    """
    from baselith.core.reasoning.history_summary import SUMMARY_LABEL

    return message.role == "user" and not text.startswith(
        (SUMMARY_LABEL, _COMPACT_MARKER)
    )


def _compact_blocks(message: Message) -> tuple[Message, int]:
    """Return a copy of *message* with its long text collapsed, and the saving.

    What the user wrote is left alone: an instruction given in an earlier turn
    still holds, and an excerpt of it can lose the part that matters.

    Only two block kinds are touched. A ``ToolUseBlock`` carries the call the
    model made and the id its result is correlated by, so shortening it breaks
    the pairing the provider validates. A turn containing a ``ThinkingBlock``
    is skipped whole: leaving it alone lets compaction start after it, so the
    oldest thinking blocks (a leading run, which stays valid) are kept instead
    of being stripped by :func:`compact_message_history`.

    Args:
        message: The message to compact.

    Returns:
        ``(message, tokens_saved)`` — the original object when nothing changed.
    """
    from dataclasses import replace

    from baselith.core.services.llm.messages import (
        TextBlock,
        ThinkingBlock,
        ToolResultBlock,
    )

    if any(isinstance(block, ThinkingBlock) for block in message.content):
        return message, 0

    saved = 0
    blocks = []
    for block in message.content:
        gained = 0
        if isinstance(block, TextBlock) and is_user_text(message, block.text):
            pass
        elif isinstance(block, TextBlock):
            block, gained = _shorten(block, "text", block.text)
        elif isinstance(block, ToolResultBlock):
            block, gained = _shorten(block, "content", block.content)
        saved += gained
        blocks.append(block)

    if saved <= 0:
        # Not merely "nothing to do": re-compacting an already-short excerpt
        # can *grow* the estimate (the marker is itself tokens), and applying
        # that would both re-prefix the text and push the running total the
        # wrong way. The marker guard below makes this unreachable for a block
        # this function wrote; the check keeps it unreachable for any other.
        return message, 0
    return replace(message, content=blocks), saved


def _block_size(block: Any) -> int:
    """Every block's weight, not only the two that are compactable.

    A ``ToolUseBlock``'s arguments and a ``ThinkingBlock``'s payload are
    sent and billed like any other content. Counting them as zero let a
    history dominated by either measure as comfortably under budget and
    never compact at all, which is the case compaction exists for.
    """
    for attribute in ("text", "content"):
        value = getattr(block, attribute, None)
        if isinstance(value, str):
            return estimate_tokens(value)
    for attribute in ("input", "payload"):
        value = getattr(block, attribute, None)
        if isinstance(value, dict):
            return estimate_tokens(json.dumps(value, default=str))
    data = getattr(block, "data", None) or getattr(block, "url", None)
    return estimate_tokens(data) if isinstance(data, str) else 0


def message_token_size(message: Message) -> int:
    """Estimated tokens of one message, every block kind counted.

    Args:
        message: The message to measure.

    Returns:
        The summed estimate over its blocks.
    """
    return sum(_block_size(block) for block in message.content)


def compact_message_history(
    history: list[Message],
    max_tokens: int | None = None,
    *,
    keep_recent: int = 4,
    protect_head: int = 1,
    protect: frozenset[int] = frozenset(),
) -> list[Message]:
    """Bound a :class:`~baselith.core.services.llm.messages.Message` history.

    The structural counterpart to :func:`compact_history`. A message loop
    cannot be bounded by dropping turns: a provider rejects a conversation
    whose ``tool_use`` has no answering ``tool_result``, and the first user
    turn is the task itself. So no turn is ever removed — the *contents* of
    the assistant's older text and of older tool results are collapsed to head
    excerpts, which shrinks the prompt while leaving every id and every pairing
    exactly where the API expects them. The user's own text is never cut here,
    in any turn (:func:`is_user_text`).

    Thinking blocks are the exception. Each one's signature binds every
    message before it, so rewriting an earlier turn invalidates every later
    thinking block. When a pass changes anything, every thinking block from
    the first changed message onward is dropped (see :func:`strip_thinking`);
    thinking blocks before it stay. A pass that changes nothing returns the
    history with every block intact.

    Args:
        history: Messages, oldest first.
        max_tokens: Token budget; defaults to :func:`history_token_budget`.
            ``0`` (or negative) disables compaction.
        keep_recent: Number of newest messages always kept intact.
        protect_head: Number of oldest messages never compacted — ``1``
            keeps the task; the summarised path passes ``2`` so the summary
            turn after it is not cut down to an excerpt.
        protect: Further positions never compacted: the task, when earlier
            turns of the conversation come before it.

    Returns:
        A new list; the input and its messages are not mutated.
    """
    budget = history_token_budget() if max_tokens is None else max_tokens
    if budget <= 0 or not history:
        return list(history)

    result = list(history)
    total = sum(message_token_size(message) for message in result)
    if total <= budget:
        return result
    target = _trim_target(budget)

    compacted = 0
    first_changed: int | None = None
    # Index 0 is usually the task the loop was given; compacting it would leave
    # the model guessing at its own objective, so ``protect_head`` starts at 1.
    cutoff = max(len(result) - keep_recent, 0)
    for index in range(max(protect_head, 0), cutoff):
        if total <= target:
            break
        if index in protect:
            continue
        replacement, saved = _compact_blocks(result[index])
        if not saved:
            continue
        result[index] = replacement
        total -= saved
        compacted += 1
        if first_changed is None:
            first_changed = index

    if first_changed is not None:
        # Every later thinking block was signed over the text just rewritten.
        result = strip_thinking(result, start=first_changed)
        logger.debug(
            "react_message_history_compacted messages=%d budget=%d est_tokens=%d "
            "thinking_stripped_from=%d",
            compacted,
            budget,
            total,
            first_changed,
        )
    return result


__all__ = [
    "compact_history",
    "compact_message_history",
    "compact_messages",
    "history_token_budget",
    "is_user_text",
    "message_token_size",
    "strip_thinking",
]
