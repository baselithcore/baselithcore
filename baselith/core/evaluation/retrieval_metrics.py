"""Rank-based retrieval metrics: recall@k, reciprocal rank, nDCG@k.

Pure functions over a ranked list of document ids and the set of ids that
answer the query. They know nothing about how the ranking was produced, so the
same code grades a deterministic stand-in pipeline in CI and a real embedding
model run by hand (``scripts/run_retrieval_evals.py``).

Relevance is binary (a document answers the query or it does not). A document
that appears more than once in ``ranked`` counts at its first position only.
Each metric is in ``[0, 1]``, higher is better; a query with no relevant
document has no defined score and raises ``ValueError``.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Sequence

__all__ = ["mean", "ndcg_at_k", "recall_at_k", "reciprocal_rank"]


def _first_occurrences(ranked: Sequence[str]) -> list[str]:
    """``ranked`` with every repeat after the first occurrence removed."""
    return list(dict.fromkeys(ranked))


def _require_relevant(relevant: Collection[str]) -> None:
    if not relevant:
        raise ValueError("a query with no relevant document has no retrieval score")


def recall_at_k(ranked: Sequence[str], relevant: Collection[str], k: int) -> float:
    """Fraction of the relevant documents found in the first ``k`` ranks.

    Args:
        ranked: Document ids, best first.
        relevant: Ids that answer the query (non-empty).
        k: Cut-off, at least 1.

    Returns:
        ``|relevant ∩ top-k| / |relevant|``.

    Raises:
        ValueError: When ``k < 1`` or ``relevant`` is empty.
    """
    if k < 1:
        raise ValueError("k must be at least 1")
    _require_relevant(relevant)
    wanted = set(relevant)
    found = wanted.intersection(_first_occurrences(ranked)[:k])
    return len(found) / len(wanted)


def reciprocal_rank(ranked: Sequence[str], relevant: Collection[str]) -> float:
    """``1 / rank`` of the first relevant document, ``0.0`` when none is ranked.

    Raises:
        ValueError: When ``relevant`` is empty.
    """
    _require_relevant(relevant)
    wanted = set(relevant)
    for rank, doc_id in enumerate(_first_occurrences(ranked), start=1):
        if doc_id in wanted:
            return 1.0 / rank
    return 0.0


def ndcg_at_k(ranked: Sequence[str], relevant: Collection[str], k: int) -> float:
    """Normalised discounted cumulative gain at ``k`` with binary gains.

    The gain of a relevant document at rank ``r`` is ``1 / log2(r + 1)``; the
    result is divided by the gain of the ideal ranking (every relevant
    document first, at most ``k`` of them).

    Raises:
        ValueError: When ``k < 1`` or ``relevant`` is empty.
    """
    if k < 1:
        raise ValueError("k must be at least 1")
    _require_relevant(relevant)
    wanted = set(relevant)
    top = _first_occurrences(ranked)[:k]
    gain = sum(
        1.0 / math.log2(rank + 1)
        for rank, doc_id in enumerate(top, start=1)
        if doc_id in wanted
    )
    ideal = sum(1.0 / math.log2(rank + 1) for rank in range(1, min(len(wanted), k) + 1))
    return gain / ideal


def mean(values: Iterable[float]) -> float:
    """Arithmetic mean, ``0.0`` for no values (an empty group scores nothing)."""
    items = list(values)
    return sum(items) / len(items) if items else 0.0
