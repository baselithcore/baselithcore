"""Remove what a longer, older version of a document left in the store.

Chunk ids are deterministic per tenant, document and position, so indexing a
document again overwrites its chunks in place. When the new version has fewer, the
old tail stays searchable until it is deleted here, after the new version is
written: a failure in between leaves a document that is readable, not absent.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from baselith.core.context import get_current_tenant_id
from baselith.core.observability.logging import get_logger
from baselith.core.services.vectorstore.chunking import chunk_point_id

logger = get_logger(__name__)


async def stored_chunk_counts(
    store: Any, document_ids: Sequence[str], collection: str | None
) -> dict[str, int]:
    """Chunks each document has in the store; unknown documents are left out."""
    tenant = get_current_tenant_id()
    wanted = set(document_ids)
    counts: dict[str, int] = {}
    try:
        points = await store.retrieve(
            [chunk_point_id(doc_id, 0, tenant) for doc_id in document_ids],
            collection_name=collection,
        )
        for point in points or []:
            payload = getattr(point, "payload", None) or {}
            doc_id, count = payload.get("document_id"), payload.get("chunk_count")
            if doc_id in wanted and isinstance(count, int):
                counts[doc_id] = count
    except Exception as exc:
        logger.warning(
            f"Stored version of {len(document_ids)} documents unreadable, chunks of "
            f"an older, longer version may remain: {exc}"
        )
    return counts


async def delete_stale_tails(
    store: Any,
    collection: str | None,
    before: dict[str, int],
    after: dict[str, int],
) -> None:
    """Delete chunks ``after..before-1`` of every document that got shorter."""
    tenant = get_current_tenant_id()
    stale = [
        chunk_point_id(doc_id, index, tenant)
        for doc_id, keep in after.items()
        for index in range(keep, before.get(doc_id, 0))
    ]
    if not stale:
        return
    target = collection or store.config.collection_name
    await store.provider.delete(collection_name=target, point_ids=stale)
    # Written past the service, so the search cache must be told here: the tail
    # could have been cached between the index and this delete.
    invalidate = getattr(store, "invalidate_search_cache", None)
    if invalidate is not None:
        await invalidate(target)


__all__ = ["delete_stale_tails", "stored_chunk_counts"]
