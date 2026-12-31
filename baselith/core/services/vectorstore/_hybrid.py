"""Hybrid search: the vector ranking and the keyword ranking, merged.

The two rankings are merged by reciprocal rank, which needs no common scale: a
point gains ``1 / (60 + rank)`` from each ranking it appears in. Results are in
merged order while each keeps its cosine similarity as ``score``, so a relevance
floor means the same thing whether hybrid search is on or off.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any, Final

from baselith.core.observability.logging import get_logger
from baselith.core.services.vectorstore._lexical_store import LexicalStore

logger = get_logger(__name__)

#: Fewest candidates read from each ranking: a point in third place of both has
#: to be seen by both to come out first.
LEG_DEPTH: Final = 20

_RRF_K: Final = 60

#: Seconds the keyword ranking may still take once the vector one has answered.
LEXICAL_GRACE_SECONDS: Final = 2.0

_warned: set[str] = set()


async def hybrid_store(provider: Any, collection_name: str) -> LexicalStore | None:
    """The provider, when it can search the collection by keyword too."""
    if not isinstance(provider, LexicalStore):
        return None
    try:
        ready = await provider.lexical_ready(collection_name)
    except Exception as exc:
        logger.debug(f"Keyword index of '{collection_name}' not checked: {exc}")
        return None
    if ready:
        return provider
    if collection_name not in _warned:
        _warned.add(collection_name)
        logger.warning(
            f"Hybrid search is on but collection '{collection_name}' has no keyword "
            "index, so it is searched by vector only. Add one with: baselith "
            f"vectorstore enable-hybrid --collection {collection_name}"
        )
    return None


async def hybrid_search(
    store: Any,
    collection_name: str,
    query_vector: Sequence[float],
    query_text: str,
    limit: int,
    **kwargs: Any,
) -> tuple[list[Any], bool]:
    """Search by vector and by keyword at once and merge the two rankings.

    The vector search is the one that must work: its errors are the caller's,
    while a keyword search that fails or lags is left out.

    Returns:
        The hits, and whether both rankings are in them.
    """
    depth = max(limit, LEG_DEPTH)
    keywords = asyncio.create_task(
        store.lexical_search(collection_name, query_vector, query_text, depth, **kwargs)
    )
    # Read the outcome even when nobody waits for it any more.
    keywords.add_done_callback(lambda task: task.cancelled() or task.exception())
    try:
        dense = await store.search(
            collection_name=collection_name,
            query_vector=query_vector,
            limit=depth,
            **kwargs,
        )
    except BaseException:
        keywords.cancel()
        raise
    try:
        lexical = await asyncio.wait_for(keywords, LEXICAL_GRACE_SECONDS)
    except Exception as exc:
        store.forget_lexical(collection_name)
        logger.warning(
            f"Keyword search in '{collection_name}' failed, vector results only: "
            f"{type(exc).__name__}: {exc}"
        )
        return dense[:limit], False
    return fuse(dense, lexical)[:limit], True


def fuse(*rankings: Sequence[Any]) -> list[Any]:
    """Merge rankings of hits by reciprocal rank; ties keep first-seen order."""
    hits: dict[str, Any] = {}
    gains: dict[str, float] = {}
    for ranking in rankings:
        for rank, hit in enumerate(ranking, start=1):
            key = str(hit.id)
            hits.setdefault(key, hit)
            gains[key] = gains.get(key, 0.0) + 1 / (_RRF_K + rank)
    return [hits[key] for key in sorted(gains, key=gains.__getitem__, reverse=True)]


__all__ = [
    "LEG_DEPTH",
    "LEXICAL_GRACE_SECONDS",
    "fuse",
    "hybrid_search",
    "hybrid_store",
]
