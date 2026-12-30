"""Retrieval policy of the standard RAG handler: relevance floor, query condensation.

Two pure, dependency-free pieces the handler applies around the vector search,
both off by default (``CHAT_MIN_RELEVANCE_SCORE=0``, ``CHAT_QUERY_CONDENSATION=off``).
They are meant to be switched on together:

* :func:`condense_query` gives a short follow-up ("and the second one?") the
  topic of the question before it, so the search has something to find.
* :func:`apply_relevance_floor` drops chunks the store scored below a value,
  so weak context never reaches the prompt and a question nothing in the
  knowledge base answers gets the fixed "not found" reply instead of a guess.

A floor without condensation hurts follow-ups: the bare question scores low
against everything, so the whole result set is dropped.

Lives next to the handler and is imported by it only when a setting turns it
on, so a deployment that keeps both off never loads this module.
"""

from __future__ import annotations

import math
from typing import Any, Final, NamedTuple

from baselith.core.orchestration.handlers.rag_prompt import _TURN_SEPARATOR

#: Condensation modes this module implements.
CONDENSATION_MODES: Final = ("off", "concat")
#: A previous question is cut to this many characters before it is appended.
PREVIOUS_QUESTION_MAX_CHARS: Final = 200
#: Where a user turn ends and its answer begins in the formatted history.
_ANSWER_MARKER: Final = "\nAssistant:"
#: The history opens with a bare ``User: `` (no separator) when it holds one turn.
_FIRST_TURN_PREFIX: Final = _TURN_SEPARATOR.lstrip("\n")


class FloorOutcome(NamedTuple):
    """Result of :func:`apply_relevance_floor`."""

    kept: list[Any]
    """Results at or above the floor, plus every result that carries no usable score."""
    dropped: int
    """How many results scored below the floor."""
    unscored: int
    """How many results were kept because they carry no finite numeric score."""


def _score_of(result: Any) -> float | None:
    """The result's finite numeric score, or ``None`` when it has none."""
    score = getattr(result, "score", None)
    if isinstance(score, bool) or not isinstance(score, int | float):
        return None
    return float(score) if math.isfinite(score) else None


def apply_relevance_floor(results: list[Any], floor: float) -> FloorOutcome:
    """Drop the results the store scored below ``floor``.

    The comparison is on ``result.score`` as the store returned it: the
    re-ranker's score when it ran, the vector similarity otherwise. The two
    are on different scales, so ``floor`` belongs to one deployment's models.
    A result with no score (``None``, not a number, not finite) is kept and
    counted in ``unscored``: failing open loses an answer less often than
    failing closed on a store that does not score.

    Args:
        results: Hits best-first, each with a ``score`` attribute.
        floor: Minimum score to keep. ``0`` or less (or not a finite number)
            disables the floor and returns ``results`` itself.

    Returns:
        The kept results in their original order, the number dropped and the
        number kept for lack of a score.
    """
    if not math.isfinite(floor) or floor <= 0.0:
        return FloorOutcome(results, 0, 0)
    kept: list[Any] = []
    unscored = 0
    for result in results:
        score = _score_of(result)
        if score is None:
            unscored += 1
            kept.append(result)
        elif score >= floor:
            kept.append(result)
    return FloorOutcome(kept, len(results) - len(kept), unscored)


def previous_user_question(history_text: str) -> str:
    """The user's question in the last turn of the formatted history.

    Reads the format ``ChatHistoryManager.load`` produces: turns of
    ``User: <question>\\nAssistant: <answer>`` separated by a blank line,
    optionally preceded by a summary block. Only the question is returned,
    on one line and cut to :data:`PREVIOUS_QUESTION_MAX_CHARS`. An answer that
    itself contains a turn separator makes the parse land inside it, which
    only changes the search text, never the prompt.

    Args:
        history_text: The history as the chat service puts it in the context.

    Returns:
        The question, or ``""`` when no verbatim turn is there to read.
    """
    text = history_text.strip()
    start = text.rfind(_TURN_SEPARATOR)
    if start >= 0:
        turn = text[start + len(_TURN_SEPARATOR) :]
    elif text.startswith(_FIRST_TURN_PREFIX):
        turn = text[len(_FIRST_TURN_PREFIX) :]
    else:
        return ""
    question = " ".join(turn.split(_ANSWER_MARKER, 1)[0].split())
    return question[:PREVIOUS_QUESTION_MAX_CHARS].rstrip()


def needs_condensation(query: str, history_text: str, *, max_words: int = 12) -> bool:
    """Whether ``query`` is a short question asked in the middle of a conversation.

    The one test both condensation modes share: there is history to read, and
    the question has at most ``max_words`` whitespace-separated words. A longer
    question is treated as standalone, and a first turn has nothing to add.

    Args:
        query: The user's question as typed.
        history_text: The formatted history (``""`` for a first turn).
        max_words: Longer questions are standalone.

    Returns:
        ``True`` when the search text may be built from the history.
    """
    return bool(history_text.strip()) and len(query.split()) <= max_words


def condense_query(
    query: str,
    history_text: str,
    *,
    mode: str = "concat",
    max_words: int = 12,
) -> str:
    """The text to search with for ``query``, given the conversation so far.

    ``concat`` appends the previous user question, on a new line, to a short
    question: ``<question>\\n<previous question>``. A question of more than
    ``max_words`` whitespace-separated words, one that already contains the
    previous question, or a conversation with no readable previous turn is
    searched as typed. Answers are never used: they are the model's words and
    can quote documents. The prompt keeps the question as the user typed it;
    only the search text changes.

    Word counting is whitespace-based, so a language written without spaces
    reads as one word: leave condensation ``off`` for those.

    The ``llm`` mode (``CHAT_QUERY_CONDENSATION=llm``) is not here: it calls a
    model, so it lives in :mod:`~baselith.core.orchestration.handlers.query_rewrite`.

    Args:
        query: The user's question as typed.
        history_text: The formatted history (``""`` for a first turn).
        mode: ``"off"`` or ``"concat"``.
        max_words: Longer questions are treated as standalone.

    Returns:
        The search text: ``query`` itself, or the condensed form.

    Raises:
        ValueError: When ``mode`` is not one of :data:`CONDENSATION_MODES`.
    """
    if mode not in CONDENSATION_MODES:
        raise ValueError(f"unknown query condensation mode: {mode!r}")
    if mode == "off" or not needs_condensation(
        query, history_text, max_words=max_words
    ):
        return query
    previous = previous_user_question(history_text)
    if not previous or previous.casefold() in query.casefold():
        return query
    return f"{query}\n{previous}"


__all__ = [
    "CONDENSATION_MODES",
    "PREVIOUS_QUESTION_MAX_CHARS",
    "FloorOutcome",
    "apply_relevance_floor",
    "condense_query",
    "needs_condensation",
    "previous_user_question",
]
