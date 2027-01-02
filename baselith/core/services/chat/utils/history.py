"""
Chat history manager.

Provides conversation history management with caching and summarization.
"""

from __future__ import annotations

import asyncio
import weakref
from typing import Any

from baselith.core.cache.protocols import AnyCache as CacheProtocol

HistoryTurns = list[dict[str, str]]
HistorySummary = str
SUMMARY_HEADER = "Conversation summary:"
SUMMARY_DIVIDER = "\n\n---\n\n"

#: One lock per live conversation, shared by every manager in the process.
#: ``append_turn`` is a read-modify-write of one cache entry: two requests on
#: the same conversation (a double-submit, two open tabs) each read the old
#: turns and the second ``set`` silently dropped the first request's turn.
#: Weak values: a conversation nobody is appending to holds no lock. This
#: serialises writers within one process; the cache protocol has no
#: compare-and-set, so writers on different workers can still interleave.
_append_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


#: Characters per token assumed when a token cap bounds text. Low on purpose:
#: prose in most languages runs to four or more.
_CHARS_PER_TOKEN = 3
_OMITTED = "\n[... {count} characters left out ...]\n"


def _shorten(text: str, limit: int) -> str:
    """``text`` within ``limit`` characters: its start and its end, not the middle."""
    if limit <= 0 or len(text) <= limit:
        return text
    tail = limit // 4
    head = limit - tail
    return text[:head] + _OMITTED.format(count=len(text) - limit) + text[-tail:]


def configured_history_limits() -> dict[str, int]:
    """The size bounds a deployment's settings put on replayed history.

    ``max_message_chars`` is ``CHAT_HISTORY_MAX_MESSAGE_CHARS``. ``max_chars``
    keeps the history within half of the request's token cap: a conversation
    whose history alone exhausts the cap fails on every new turn, and since a
    failed turn is not recorded its window never moves on.
    """
    from baselith.core.config import get_app_config
    from baselith.core.config.chat import get_chat_config
    from baselith.core.config.orchestration import get_orchestration_config

    caps = (
        get_app_config().agent_max_tokens,
        get_orchestration_config().loop_max_tokens,
    )
    cap = min((value for value in caps if value), default=0)
    return {
        "max_message_chars": get_chat_config().history_max_message_chars,
        "max_chars": cap * _CHARS_PER_TOKEN // 2,
    }


def _append_lock(conversation_id: str) -> asyncio.Lock:
    lock = _append_locks.get(conversation_id)
    if lock is None:
        lock = asyncio.Lock()
        _append_locks[conversation_id] = lock
    return lock


class ChatHistoryManager:
    """
    Manages conversation history with optional summarization.

    Stores conversation turns in a cache and can summarize older turns
    to maintain context while limiting memory usage.
    """

    def __init__(
        self,
        cache: CacheProtocol | None,
        *,
        max_turns: int,
        summary_enabled: bool = False,
        summary_max_turns: int = 8,
        summary_max_chars: int = 800,
        trim_step: int = 1,
        max_message_chars: int = 0,
        max_chars: int = 0,
    ) -> None:
        """
        Initialize history manager.

        Args:
            cache: Optional cache for storing history.
            max_turns: Maximum recent turns to keep.
            summary_enabled: Whether to summarize old turns.
            summary_max_turns: Max turns in summary.
            summary_max_chars: Max chars in summary.
            trim_step: Turns dropped at once when the window overflows. ``1``
                slides it one turn per request (the start of the history moves
                every time). A larger step keeps the start fixed until the next
                drop, so a provider's prompt cache can read the conversation
                prefix back for the requests in between; the window then
                oscillates between ``max_turns - trim_step + 1`` and
                ``max_turns`` turns instead of staying full. Clamped to
                ``1..max_turns - 1``.
            max_message_chars: Longest question or answer replayed; the middle
                of a longer one is left out. ``0`` replays them whole.
            max_chars: Longest history replayed: the oldest turns beyond it are
                left out. ``0`` sets no bound.
        """
        self._cache = cache
        self._max_turns = max_turns
        step = min(max(1, trim_step), max(1, max_turns - 1))
        self._keep_turns = max(1, max_turns - step + 1)
        self._summary_enabled = summary_enabled
        self._summary_max_turns = max(0, summary_max_turns)
        self._summary_max_chars = max(120, summary_max_chars)
        self._max_chars = max(0, max_chars)
        # Half of the whole for one message, so the newest turn always fits.
        limits = [v for v in (max_message_chars, self._max_chars // 2) if v > 0]
        self._max_message_chars = min(limits, default=0)

    async def load(self, conversation_id: str | None) -> tuple[HistoryTurns, str]:
        """
        Load conversation history.

        Args:
            conversation_id: Unique conversation identifier.

        Returns:
            Tuple of (turns, formatted_history_text).
        """
        if not conversation_id or self._cache is None:
            return [], ""

        existing_turns, summary = await self._load_payload(conversation_id)
        if not existing_turns and not summary:
            return [], ""

        trimmed = self._fitting(existing_turns[-self._max_turns :])
        sections: list[str] = []
        summary_clean = summary.strip()
        if summary_clean:
            sections.append(f"{SUMMARY_HEADER}\n{summary_clean}")
        if trimmed:
            history_lines = [
                f"User: {turn['query']}\nAssistant: {turn['answer']}"
                for turn in trimmed
            ]
            sections.append("\n\n".join(history_lines))

        history_text = SUMMARY_DIVIDER.join(part for part in sections if part).strip()
        return trimmed, history_text

    def _fitting(self, turns: HistoryTurns) -> HistoryTurns:
        """The newest ``turns`` that fit the size bounds, shortened if needed."""
        kept: HistoryTurns = []
        used = 0
        for turn in reversed(turns):
            short = {
                key: _shorten(turn[key], self._max_message_chars)
                for key in ("query", "answer")
            }
            used += len(short["query"]) + len(short["answer"])
            if kept and self._max_chars and used > self._max_chars:
                break
            kept.append(short)
        return kept[::-1]

    async def append_turn(
        self,
        conversation_id: str | None,
        history_turns: HistoryTurns,
        user_query: str,
        answer: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """
        Append a new turn to the conversation history.

        Args:
            conversation_id: Unique conversation identifier.
            history_turns: Existing history turns (unused, kept for compat).
            user_query: User's query text.
            answer: Assistant's answer text.
            metadata: Optional extra metadata.
        """
        if not conversation_id or self._cache is None:
            return

        sanitized_query = (user_query or "").strip()
        sanitized_answer = (answer or "").strip()
        if not sanitized_query or not sanitized_answer:
            return

        async with _append_lock(conversation_id):
            await self._append_locked(
                conversation_id, sanitized_query, sanitized_answer, metadata
            )

    async def _append_locked(
        self,
        conversation_id: str,
        sanitized_query: str,
        sanitized_answer: str,
        metadata: dict[str, Any] | None,
    ) -> None:
        """Read-modify-write of one conversation; caller holds its lock."""
        if self._cache is None:
            return
        existing_turns, existing_summary = await self._load_payload(conversation_id)
        combined_turns = list(existing_turns)

        turn_data: dict[str, Any] = {
            "query": sanitized_query,
            "answer": sanitized_answer,
        }
        if metadata:
            turn_data.update(metadata)

        combined_turns.append(turn_data)

        new_summary = existing_summary.strip()
        if len(combined_turns) > self._max_turns:
            overflow_count = len(combined_turns) - self._keep_turns
            if self._summary_enabled:
                overflow_turns = combined_turns[:overflow_count]
                new_summary = self._merge_summary(existing_summary, overflow_turns)
            combined_turns = combined_turns[overflow_count:]

        payload: dict[str, Any] = {"turns": combined_turns}
        if new_summary:
            payload["summary"] = new_summary
        await self._cache.set(conversation_id, payload)

    async def _load_payload(
        self, conversation_id: str
    ) -> tuple[HistoryTurns, HistorySummary]:
        """
        Retrieve history data from the cache.

        Args:
            conversation_id: Unique session identifier.

        Returns:
            Tuple[HistoryTurns, HistorySummary]: List of turns and summary text.
        """
        if self._cache is None:
            return [], ""

        stored = await self._cache.get(conversation_id)
        summary = ""
        turns: HistoryTurns = []

        if isinstance(stored, dict):
            summary = str(stored.get("summary") or "").strip()
            turns = self._sanitize_turns(stored.get("turns"))
        elif isinstance(stored, list):
            turns = self._sanitize_turns(stored)

        return turns, summary

    def _sanitize_turns(self, raw: Any) -> HistoryTurns:
        """
        Validate and format raw history data from the cache.

        Args:
            raw: Untrusted data from the cache.

        Returns:
            HistoryTurns: List of valid conversation turns.
        """
        sanitized: HistoryTurns = []
        if not isinstance(raw, list):
            return sanitized
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            past_query = (entry.get("query") or "").strip()
            past_answer = (entry.get("answer") or "").strip()
            if not past_query or not past_answer:
                continue

            clean_entry: dict[str, str] = {"query": past_query, "answer": past_answer}
            sanitized.append(clean_entry)
        return sanitized

    def _merge_summary(
        self, previous_summary: str, overflow_turns: HistoryTurns
    ) -> str:
        """
        Update the summary with new overflow turns.

        Args:
            previous_summary: The existing summarized text.
            overflow_turns: The turns being moved out of the recent window.

        Returns:
            str: The updated and potentially truncated summary.
        """
        if not overflow_turns:
            return previous_summary.strip()

        summary_lines: list[str] = [
            line.strip() for line in previous_summary.splitlines() if line.strip()
        ]

        for turn in overflow_turns:
            summary_lines.append(self._format_summary_line(turn))

        if summary_lines and self._summary_max_turns > 0:
            summary_lines = summary_lines[-self._summary_max_turns :]

        summary_text = "\n".join(summary_lines).strip()
        return self._truncate_summary(summary_text)

    def _format_summary_line(self, turn: dict[str, str]) -> str:
        """
        Format a single turn into a summary-friendly string.

        Args:
            turn: The turn dictionary with query and answer.

        Returns:
            str: Formatted line.
        """
        user_part = turn.get("query", "").strip()
        answer_part = turn.get("answer", "").strip()
        line = f"User: {user_part} → Assistant: {answer_part}"
        if len(line) > 240:
            line = f"{line[:237].rstrip()}..."
        return line

    def _truncate_summary(self, text: str) -> str:
        """
        Enforce character limits on the accumulated summary.

        Args:
            text: The full summary text.

        Returns:
            str: Truncated text with ellipsis if needed.
        """
        if len(text) <= self._summary_max_chars:
            return text

        truncated = text[: self._summary_max_chars].rstrip()
        if len(truncated) == self._summary_max_chars:
            truncated = truncated[:-1].rstrip()
        return f"{truncated}..."


__all__ = [
    "CacheProtocol",
    "ChatHistoryManager",
    "HistorySummary",
    "HistoryTurns",
    "configured_history_limits",
]
