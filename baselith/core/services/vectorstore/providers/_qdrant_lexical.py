"""The keyword index of a Qdrant collection: a sparse vector beside the dense one.

Qdrant keeps the document frequency of every word and applies the inverse
document frequency at query time (``Modifier.IDF``), so what is stored for a
point never depends on the other points.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from typing import Any

from qdrant_client import AsyncQdrantClient
from qdrant_client import models as qm

from baselith.core.observability.logging import get_logger
from baselith.core.services.vectorstore._lexical_store import (
    LexicalCoverage,
    LexicalStore,
)
from baselith.core.services.vectorstore.exceptions import VectorStoreError
from baselith.core.services.vectorstore.lexical import (
    LEXICAL_VECTOR,
    WEAK_MATCH,
    encode_document,
    encode_query,
    lexical_text,
)
from baselith.core.services.vectorstore.providers._qdrant_queries import (
    is_missing_collection,
    merge_tenant_filter,
    scope_filter_to_tenant,
)

logger = get_logger(__name__)

_MISSING = qm.Filter(must_not=[qm.HasVectorCondition(has_vector=LEXICAL_VECTOR)])


def lexical_collection_options() -> dict[str, Any]:
    """``create_collection`` arguments for a collection with a keyword index."""
    return {
        "sparse_vectors_config": {
            LEXICAL_VECTOR: qm.SparseVectorParams(modifier=qm.Modifier.IDF)
        }
    }


def _encode(payload: dict[str, Any] | None) -> qm.SparseVector:
    encoded = encode_document(lexical_text(payload or {}))
    if not encoded.indices:
        # The server refuses an empty vector, and a point without one would be
        # listed as missing for ever. No word is encoded as 0.
        return qm.SparseVector(indices=[0], values=[1.0])
    return qm.SparseVector(indices=encoded.indices, values=encoded.values)


def _with_lexical(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            **point,
            # "" names the dense vector, which these collections leave unnamed.
            "vector": {
                "": point["vector"],
                LEXICAL_VECTOR: _encode(point.get("payload")),
            },
        }
        for point in points
    ]


def _word_rarity(tenant_id: str | None) -> qm.SearchParams | None:
    """Judge how rare a word is within the tenant, when the client can ask that.

    Otherwise the whole collection is the measure: results are the tenant's own
    either way, only the weight of a word reflects the other tenants' documents.
    """
    corpus = getattr(qm, "IdfCorpusParams", None)
    if corpus is None or not tenant_id:
        return None
    scope = scope_filter_to_tenant(None, tenant_id)
    return qm.SearchParams.model_validate({"idf": corpus(corpus=scope)})


class QdrantLexicalMixin(LexicalStore):
    """Keyword indexing and search for ``QdrantProvider``."""

    client: AsyncQdrantClient

    async def _probe_lexical(self, collection_name: str) -> bool | None:
        try:
            info = await self.client.get_collection(collection_name)
        except Exception as exc:
            if is_missing_collection(exc):
                return None
            raise
        return LEXICAL_VECTOR in (info.config.params.sparse_vectors or {})

    async def points_to_store(
        self, collection_name: str, points: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """``points``, with their keywords when the collection indexes them."""
        if not points or not await self.lexical_ready(collection_name):
            return points
        return await asyncio.to_thread(_with_lexical, points)

    async def enable_lexical(self, collection_name: str) -> None:
        """See :meth:`LexicalStore.enable_lexical`. Needs Qdrant 1.18."""
        self.forget_lexical(collection_name)
        if await self.lexical_ready(collection_name):
            return
        add_vector = getattr(self.client, "create_vector_name", None)
        if add_vector is None:
            raise VectorStoreError(
                "Adding a keyword index to an existing Qdrant collection needs "
                "qdrant-client 1.18 or newer."
            )
        try:
            await add_vector(
                collection_name,
                LEXICAL_VECTOR,
                qm.SparseVectorNameConfig(
                    sparse=qm.SparseVectorConfig(modifier=qm.Modifier.IDF)
                ),
            )
        except Exception as exc:
            raise VectorStoreError(
                f"Could not add a keyword index to '{collection_name}' (an existing "
                "collection needs Qdrant server 1.18 or newer; an older server can "
                f"only have one on a new collection): {exc}"
            ) from exc
        self._remember_lexical(collection_name, True)

    async def encode_missing(
        self, collection_name: str, batch_size: int = 256
    ) -> AsyncIterator[int]:
        """See :meth:`LexicalStore.encode_missing`."""
        offset: Any = None
        while True:
            records, offset = await self.client.scroll(
                collection_name,
                scroll_filter=_MISSING,
                limit=batch_size,
                offset=offset,
                with_payload=["title", "filename", "text"],
            )
            if records:
                encoded = await asyncio.to_thread(
                    lambda batch: [_encode(record.payload) for record in batch], records
                )
                await self.client.update_vectors(
                    collection_name,
                    points=[
                        qm.PointVectors(id=record.id, vector={LEXICAL_VECTOR: vector})
                        for record, vector in zip(records, encoded, strict=True)
                    ],
                    # A point written again since it was read has newer keywords.
                    update_filter=_MISSING,
                )
                yield len(records)
            if offset is None:
                return

    async def lexical_coverage(self, collection_name: str) -> LexicalCoverage:
        """See :meth:`LexicalStore.lexical_coverage`."""
        total = await self.client.count(collection_name)
        if not await self.lexical_ready(collection_name):
            return LexicalCoverage(total.count, total.count)
        missing = await self.client.count(collection_name, count_filter=_MISSING)
        return LexicalCoverage(total.count, missing.count)

    async def lexical_search(
        self,
        collection_name: str,
        query_vector: Sequence[float],
        query_text: str,
        limit: int,
        **kwargs: Any,
    ) -> list[Any]:
        """See :meth:`LexicalStore.lexical_search`.

        One round trip for two queries: the ranking by words, and the same
        candidates scored against ``query_vector``.
        """
        terms = encode_query(query_text)
        if not terms:
            return []
        rarity = _word_rarity(kwargs.get("tenant_id"))
        scope = merge_tenant_filter(kwargs).get("query_filter")
        words = qm.SparseVector(indices=terms, values=[1.0] * len(terms))
        ranking, scored = await self.client.query_batch_points(
            collection_name,
            requests=[
                qm.QueryRequest(
                    query=words,
                    using=LEXICAL_VECTOR,
                    filter=scope,
                    params=rarity,
                    limit=limit,
                ),
                qm.QueryRequest(
                    prefetch=qm.Prefetch(
                        query=words,
                        using=LEXICAL_VECTOR,
                        filter=scope,
                        params=rarity,
                        limit=limit,
                    ),
                    query=list(query_vector),
                    limit=limit,
                    score_threshold=kwargs.get("score_threshold"),
                    with_payload=kwargs.get("with_payload", True),
                ),
            ],
        )
        hits = {point.id: point for point in scored.points}
        floor = ranking.points[0].score * WEAK_MATCH if ranking.points else 0.0
        return [
            hits[point.id]
            for point in ranking.points
            if point.id in hits and point.score >= floor
        ]


__all__ = ["QdrantLexicalMixin", "lexical_collection_options"]
