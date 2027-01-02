"""Document building + batched flush for the indexing service.

Extracted from ``service.py`` (module size cap). ``flush_index_batch`` indexes
many documents in a single ``vectorstore.index`` call — one embedding pass and
one bulk upsert per batch instead of one round-trip per document — and falls
back to per-document indexing if the batch fails, so a single poison document
cannot drop its whole batch.
"""

from __future__ import annotations

from typing import Any

from baselith.core.models.domain import Document
from baselith.core.observability.logging import get_logger

from .state import IndexedDocument, IndexingStats

logger = get_logger(__name__)


def build_document(item: Any, config: Any = None) -> Document | None:
    """Turn a raw source item into a domain :class:`Document` (None if empty).

    With ``config.hierarchical_chunks`` on, it is cut into small chunks that point
    at the passage around them, unless its reader already made chunks.
    """
    content = item.content
    if not content:
        return None
    doc = Document(id=item.uid, content=content, metadata=item.metadata or {})
    if "source" not in doc.metadata:
        doc.metadata["source"] = getattr(item, "clean_path", item.uid)
    hierarchical = getattr(config, "hierarchical_chunks", False) is True
    if hierarchical and not doc.metadata.get("ingestion_chunks"):
        from baselith.core.services.vectorstore.parent_chunks import (
            hierarchical_chunks,
        )

        name = doc.metadata.get("filename") or doc.metadata["source"]
        doc.metadata["ingestion_chunks"] = hierarchical_chunks(
            item.uid, content, str(name)
        )
    return doc


#: Metadata the registry must not keep: a reader's pre-computed chunks carry
#: the document text several times over (text, embedding text, context, body),
#: nothing reads them back from the registry, and the registry lives for the
#: life of the process and is written to one Redis value after every run.
_REGISTRY_EXCLUDED_METADATA = frozenset({"ingestion_chunks"})


def _record_indexed(
    item: Any,
    indexed_items: dict[str, IndexedDocument],
    source: str = "",
    signature: str = "",
) -> None:
    indexed_items[item.uid] = IndexedDocument(
        fingerprint=item.fingerprint,
        source=source,
        signature=signature,
        metadata={
            key: value
            for key, value in (item.metadata or {}).items()
            if key not in _REGISTRY_EXCLUDED_METADATA
        },
    )


def _short_of(written: Any, expected: int) -> bool:
    """True when the store reported writing fewer documents than we sent.

    ``VectorStoreService.index`` swallows embedding and upsert errors and
    reports the shortfall through its return value instead of raising, so the
    count — not just the absence of an exception — decides whether a batch
    really landed. A non-``int`` result means the injected store does not
    report counts (test doubles, out-of-tree providers); there is nothing to
    compare, so we keep the historical optimistic reading.
    """
    return (
        isinstance(written, int)
        and not isinstance(written, bool)
        and written < expected
    )


async def flush_index_batch(
    *,
    vectorstore: Any,
    embedder: Any,
    collection_name: str,
    batch: list[tuple[Any, Document]],
    indexed_items: dict[str, IndexedDocument],
    stats: IndexingStats,
    source: str = "",
    signature: str = "",
) -> None:
    """Index a batch and drop what longer, older versions of it left behind.

    A document that got shorter overwrites only its first chunks; the rest of the
    old text would stay searchable. See :func:`_write_batch` for the write itself.
    """
    if not batch:
        return
    from baselith.core.services.vectorstore._stale_chunks import (
        delete_stale_tails,
        stored_chunk_counts,
    )

    ids = [doc.id for _, doc in batch]
    before = await stored_chunk_counts(vectorstore, ids, collection_name)
    await _write_batch(
        vectorstore=vectorstore,
        embedder=embedder,
        collection_name=collection_name,
        batch=batch,
        indexed_items=indexed_items,
        stats=stats,
        source=source,
        signature=signature,
    )
    if not before:
        return
    # Read back, not computed: a document that failed to write keeps its chunks.
    after = await stored_chunk_counts(vectorstore, list(before), collection_name)
    try:
        await delete_stale_tails(vectorstore, collection_name, before, after)
    except Exception as exc:
        logger.warning(f"[indexing] Old chunks of rewritten documents remain: {exc}")


async def _write_batch(
    *,
    vectorstore: Any,
    embedder: Any,
    collection_name: str,
    batch: list[tuple[Any, Document]],
    indexed_items: dict[str, IndexedDocument],
    stats: IndexingStats,
    source: str = "",
    signature: str = "",
) -> None:
    """Index a batch of ``(item, Document)`` pairs in one call.

    On success records each item as indexed and bumps ``stats.new_documents``.
    On batch failure, retries each document on its own so the good ones still
    land and only the failing document is dropped (with a log line).

    A batch counts as failed both when ``index()`` raises **and** when it
    reports fewer written documents than were handed to it — the vector store
    turns embedding/upsert errors into a reduced count rather than an
    exception. Recording an item as indexed writes its fingerprint into the
    incremental-run registry, so a document marked on a failed write would be
    skipped by every later run and never reach the store.

    The isolation this provides is only as strong as the store's error
    reporting: it covers everything the upsert surfaces synchronously. That is
    why the indexing path upserts with ``wait=True`` (see
    ``baselith.core.services.vectorstore._indexing``) — a fire-and-forget write would
    acknowledge before the failure is known and defeat the fallback.
    """
    docs = [doc for _, doc in batch]
    reason: str | None = None
    try:
        written = await vectorstore.index(
            documents=docs,
            collection_name=collection_name,
            embedder=embedder,
        )
    except Exception as exc:
        reason = str(exc)
    else:
        if _short_of(written, len(docs)):
            reason = f"only {written}/{len(docs)} documents written"

    if reason is None:
        for item, _ in batch:
            _record_indexed(item, indexed_items, source, signature)
            stats.new_documents += 1
        return

    logger.warning(
        f"[indexing] Batch of {len(docs)} failed ({reason}); retrying per-document"
    )
    for item, doc in batch:
        try:
            written_one = await vectorstore.index(
                documents=[doc],
                collection_name=collection_name,
                embedder=embedder,
            )
        except Exception as inner:
            logger.error(f"[indexing] Failed to index {item.uid}: {inner}")
            stats.failed_documents += 1
            continue
        if _short_of(written_one, 1):
            logger.error(
                f"[indexing] Failed to index {item.uid}: vector store wrote nothing"
            )
            stats.failed_documents += 1
            continue
        _record_indexed(item, indexed_items, source, signature)
        stats.new_documents += 1


__all__ = ["build_document", "flush_index_batch"]
