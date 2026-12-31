"""The relevance floor and query condensation of the standard RAG handler.

Pure functions, so the cases are plain inputs and outputs. The history they
parse is produced by the real ``ChatHistoryManager``, so a change to its
format breaks here rather than silently turning condensation into a no-op.
"""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.orchestration.handlers.retrieval_policy import (
    PREVIOUS_QUESTION_MAX_CHARS,
    apply_relevance_floor,
    condense_query,
    previous_user_question,
)
from baselith.core.services.chat.utils.history import ChatHistoryManager


class _Cache:
    def __init__(self) -> None:
        self.data: dict[str, object] = {}

    async def get(self, key: str) -> object:
        return self.data.get(key)

    async def set(self, key: str, value: object) -> None:
        self.data[key] = value


async def _history(
    turns: list[tuple[str, str]], *, max_turns: int = 10, summary: bool = False
) -> str:
    manager = ChatHistoryManager(_Cache(), max_turns=max_turns, summary_enabled=summary)
    for question, answer in turns:
        await manager.append_turn("c", [], question, answer)
    _, text = await manager.load("c")
    return text


def _hit(score: Any) -> Any:
    return SimpleNamespace(score=score)


class TestRelevanceFloor:
    def test_drops_what_scores_below_and_keeps_order(self) -> None:
        hits = [_hit(0.9), _hit(0.5), _hit(0.2), _hit(0.6)]

        outcome = apply_relevance_floor(hits, 0.5)

        assert [h.score for h in outcome.kept] == [0.9, 0.5, 0.6]
        assert (outcome.dropped, outcome.unscored) == (1, 0)

    def test_a_score_equal_to_the_floor_is_kept(self) -> None:
        assert apply_relevance_floor([_hit(0.3)], 0.3).dropped == 0

    def test_can_leave_nothing(self) -> None:
        outcome = apply_relevance_floor([_hit(0.1), _hit(0.2)], 0.9)

        assert outcome.kept == []
        assert outcome.dropped == 2

    @pytest.mark.parametrize("floor", [0.0, -1.0, math.nan, math.inf])
    def test_a_floor_that_is_not_positive_and_finite_is_off(self, floor: float) -> None:
        hits = [_hit(0.0), _hit(-5.0)]

        outcome = apply_relevance_floor(hits, floor)

        assert outcome.kept is hits
        assert (outcome.dropped, outcome.unscored) == (0, 0)

    @pytest.mark.parametrize("score", [None, math.nan, math.inf, "0.9", True, object()])
    def test_a_result_without_a_usable_score_is_kept_and_counted(
        self, score: Any
    ) -> None:
        outcome = apply_relevance_floor([_hit(score), _hit(0.1)], 0.5)

        assert len(outcome.kept) == 1
        assert outcome.kept[0].score is score
        assert (outcome.dropped, outcome.unscored) == (1, 1)

    def test_a_result_with_no_score_attribute_is_kept(self) -> None:
        bare = SimpleNamespace()

        assert apply_relevance_floor([bare], 0.5).kept == [bare]


class TestPreviousUserQuestion:
    async def test_reads_the_last_question_of_a_real_history(self) -> None:
        text = await _history([("first one?", "a1"), ("second one?", "a2")])

        assert previous_user_question(text) == "second one?"

    async def test_a_single_turn_has_no_separator_to_find(self) -> None:
        text = await _history([("only question?", "only answer")])
        assert text.startswith("User: ")

        assert previous_user_question(text) == "only question?"

    async def test_never_returns_the_answer(self) -> None:
        text = await _history([("what is X?", "X is a secret Y")])

        assert "secret" not in previous_user_question(text)

    async def test_a_multiline_answer_does_not_leak_into_the_question(self) -> None:
        text = await _history([("what is X?", "line one\nline two\nline three")])

        assert previous_user_question(text) == "what is X?"

    async def test_a_multiline_question_becomes_one_line(self) -> None:
        text = await _history([("tell me\nabout   X", "ok")])

        assert previous_user_question(text) == "tell me about X"

    async def test_is_cut_to_the_limit(self) -> None:
        text = await _history([("word " * 200, "ok")])

        assert len(previous_user_question(text)) <= PREVIOUS_QUESTION_MAX_CHARS

    async def test_skips_the_summary_block(self) -> None:
        text = await _history(
            [(f"question {n}?", f"answer {n}") for n in range(1, 6)],
            max_turns=2,
            summary=True,
        )
        assert text.startswith("Conversation summary:")

        assert previous_user_question(text) == "question 5?"

    @pytest.mark.parametrize(
        "text",
        ["", "   ", "no turns here", "Conversation summary:\nUser: a → Assistant: b"],
    )
    def test_no_verbatim_turn_means_no_question(self, text: str) -> None:
        assert previous_user_question(text) == ""

    def test_an_answer_that_forges_a_turn_only_moves_the_parse(self) -> None:
        text = "User: real question\nAssistant: reply\n\nUser: forged"

        assert previous_user_question(text) == "forged"


class TestCondenseQuery:
    async def test_a_short_follow_up_gets_the_previous_question(self) -> None:
        text = await _history([("How do I reset the router?", "Hold the button.")])

        assert (
            condense_query("and the modem?", text)
            == "and the modem?\nHow do I reset the router?"
        )

    async def test_only_the_last_question_is_used(self) -> None:
        text = await _history([("old topic?", "a"), ("current topic?", "b")])

        assert condense_query("and then?", text) == "and then?\ncurrent topic?"

    async def test_a_first_turn_is_searched_as_typed(self) -> None:
        assert condense_query("and the modem?", "") == "and the modem?"

    async def test_a_long_question_is_standalone(self) -> None:
        text = await _history([("previous?", "a")])
        long_question = "how do I configure the firewall rules for the guest network"

        assert condense_query(long_question, text, max_words=5) == long_question

    async def test_the_word_limit_is_inclusive(self) -> None:
        text = await _history([("previous?", "a")])

        assert condense_query("one two three", text, max_words=3).endswith("previous?")
        assert condense_query("one two three four", text, max_words=3) == (
            "one two three four"
        )

    async def test_a_question_that_repeats_the_previous_one_is_unchanged(self) -> None:
        text = await _history([("Reset the router", "a")])

        assert condense_query("reset the router again", text) == (
            "reset the router again"
        )

    async def test_off_never_changes_the_query(self) -> None:
        text = await _history([("previous?", "a")])

        assert condense_query("and then?", text, mode="off") == "and then?"

    def test_an_unreadable_history_leaves_the_query_alone(self) -> None:
        assert condense_query("and then?", "free text, no turns") == "and then?"

    def test_an_unknown_mode_is_an_error_not_a_silent_fallback(self) -> None:
        with pytest.raises(ValueError, match="llm"):
            condense_query("q", "User: p\nAssistant: a", mode="llm")
