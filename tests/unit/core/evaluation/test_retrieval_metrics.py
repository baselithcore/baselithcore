"""Known-value checks for the rank-based retrieval metrics."""

from __future__ import annotations

import math

import pytest

from baselith.core.evaluation.retrieval_metrics import (
    mean,
    ndcg_at_k,
    recall_at_k,
    reciprocal_rank,
)


class TestRecallAtK:
    def test_counts_the_relevant_documents_inside_the_cut(self) -> None:
        ranked = ["a", "x", "b", "y", "c"]

        assert recall_at_k(ranked, {"a", "b", "c"}, 3) == pytest.approx(2 / 3)
        assert recall_at_k(ranked, {"a", "b", "c"}, 5) == 1.0
        assert recall_at_k(ranked, {"a", "b", "c"}, 1) == pytest.approx(1 / 3)

    def test_nothing_found_is_zero(self) -> None:
        assert recall_at_k(["x", "y"], {"a"}, 5) == 0.0

    def test_a_repeated_document_takes_one_rank(self) -> None:
        # Two chunks of "x" must not push "a" out of a cut of two.
        assert recall_at_k(["x", "x", "a"], {"a"}, 2) == 1.0

    def test_a_short_ranking_is_fine(self) -> None:
        assert recall_at_k(["a"], {"a", "b"}, 10) == 0.5


class TestReciprocalRank:
    @pytest.mark.parametrize(
        ("ranked", "expected"),
        [
            (["a", "x"], 1.0),
            (["x", "a"], 0.5),
            (["x", "y", "a"], 1 / 3),
            (["x", "y"], 0.0),
            ([], 0.0),
        ],
    )
    def test_is_the_inverse_of_the_first_relevant_rank(
        self, ranked: list[str], expected: float
    ) -> None:
        assert reciprocal_rank(ranked, {"a"}) == pytest.approx(expected)

    def test_the_first_of_several_relevant_documents_counts(self) -> None:
        assert reciprocal_rank(["x", "b", "a"], {"a", "b"}) == 0.5

    def test_a_repeat_does_not_push_the_hit_down(self) -> None:
        assert reciprocal_rank(["x", "x", "a"], {"a"}) == 0.5


class TestNdcgAtK:
    def test_a_perfect_ranking_is_one(self) -> None:
        assert ndcg_at_k(["a", "b", "x"], {"a", "b"}, 3) == pytest.approx(1.0)

    def test_matches_the_hand_computed_value(self) -> None:
        # relevant at ranks 2 and 3; ideal has them at ranks 1 and 2
        gain = 1 / math.log2(3) + 1 / math.log2(4)
        ideal = 1 / math.log2(2) + 1 / math.log2(3)

        assert ndcg_at_k(["x", "a", "b"], {"a", "b"}, 3) == pytest.approx(gain / ideal)

    def test_a_lower_rank_scores_lower(self) -> None:
        assert ndcg_at_k(["a", "x"], {"a"}, 2) > ndcg_at_k(["x", "a"], {"a"}, 2)

    def test_a_hit_past_the_cut_is_worth_nothing(self) -> None:
        assert ndcg_at_k(["x", "y", "a"], {"a"}, 2) == 0.0

    def test_the_ideal_is_capped_at_k(self) -> None:
        # four relevant documents, k=2, both slots filled: still a perfect score
        assert ndcg_at_k(["a", "b"], {"a", "b", "c", "d"}, 2) == pytest.approx(1.0)


class TestArguments:
    @pytest.mark.parametrize("metric", [recall_at_k, ndcg_at_k])
    def test_k_must_be_positive(self, metric) -> None:
        with pytest.raises(ValueError, match="k must"):
            metric(["a"], {"a"}, 0)

    @pytest.mark.parametrize(
        "call",
        [
            lambda: recall_at_k(["a"], set(), 1),
            lambda: reciprocal_rank(["a"], set()),
            lambda: ndcg_at_k(["a"], set(), 1),
        ],
    )
    def test_a_query_nothing_answers_has_no_score(self, call) -> None:
        with pytest.raises(ValueError, match="no relevant document"):
            call()


def test_mean() -> None:
    assert mean([1.0, 0.0, 0.5]) == 0.5
    assert mean(x for x in (2.0, 4.0)) == 3.0
    assert mean([]) == 0.0
