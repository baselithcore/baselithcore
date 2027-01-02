"""Square the index registry with the store and with what the sources read.

The registry says which documents are indexed. It can be missing (first start,
Redis flushed), describe a store that has since been emptied, or have been
written under other embedding settings; and a document a source did not list
may be gone, or merely unreadable today. The answers live here, and one rule
runs through them: **a document leaves the index only when the source it came
from was read to the end and did not list it.**

What a source may offer, all of it optional and duck-typed because sources come
from plugins:

* ``listing.incomplete``: why its last ``iter_items`` could not see everything,
  or ``None``.
* ``listing.unread``: uids of documents that are there but gave no text.
* ``current_uid(document_id, metadata)``: the uid it gives today to a stored
  document it once produced, or ``None`` for a document that is not its own.

A source that offers no ``listing`` is taken at its word when it lists
something; listing nothing is never read as "everything was removed".
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.utils.concurrency import bounded_gather

from .state import IndexedDocument, IndexingStats, IndexScope

logger = get_logger(__name__)

#: Document ids per filtered delete.
DELETE_CHUNK = 500
#: Points per page when the store is read to rebuild a registry.
_PAGE = 1000
#: Payload fields needed to recognise a document and to name it in the registry.
_RECOVERED_FIELDS = (
    "document_id",
    "origin",
    "relative_path",
    "page_id",
    "title",
    "filename",
)


def index_signature(config: Any) -> str:
    """Identify the settings that decide what a document's vectors look like.

    Two documents written under different signatures are not comparable, so a
    document whose recorded signature is not the current one is written again.
    """
    from baselith.core.config.inference import get_embedding_config
    from baselith.core.services.vectorstore import chunking, chunking_hierarchical

    embedding = get_embedding_config()
    hierarchical = getattr(config, "hierarchical_chunks", False) is True
    parts: list[Any] = [
        config.embedding_model,
        config.embedding_dim,
        embedding.document_prefix,
        # The served model takes the configured one's place only when allowed to.
        embedding.model if embedding.allow_model_substitution else None,
        chunking.DEFAULT_CHUNK_SIZE,
        chunking.DEFAULT_CHUNK_OVERLAP,
    ]
    if hierarchical:
        parts += [
            chunking_hierarchical.DEFAULT_PARENT_CHUNK_SIZE,
            chunking_hierarchical.DEFAULT_PARENT_CHUNK_OVERLAP,
            chunking_hierarchical.DEFAULT_CHILD_CHUNK_SIZE,
            chunking_hierarchical.DEFAULT_CHILD_CHUNK_OVERLAP,
        ]
    encoded = json.dumps(parts, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]


async def ensure_collection(vectorstore: Any, collection: str) -> None:
    """Create the collection when it is not there yet.

    Start-up creates it only if a plugin requires the vector store, so an
    install with the default settings had nowhere to write its documents.
    """
    names = await vectorstore.provider.list_collections()
    # pgvector folds the name to lower case, Qdrant keeps it.
    if collection not in names and collection.lower() not in names:
        await vectorstore.create_collection(collection)


async def holds_nothing(vectorstore: Any, collection: str) -> bool:
    """Whether the current tenant has no point at all in ``collection``."""
    points, _ = await vectorstore.scroll(collection, limit=1)
    return not points


async def recover_registry(
    vectorstore: Any, collection: str, sources: Iterable[tuple[str, Any]]
) -> dict[str, IndexedDocument]:
    """List the sources' documents already in the store, with no registry to ask.

    They come back without a fingerprint: each is written again if its source
    still lists it, and removed under the usual rule if not. That is also how
    documents stored under ids an earlier release used leave the index. Only
    documents a source recognises as its own are taken, so what was sent through
    the knowledge API is never touched.
    """
    owners = [
        (name, source)
        for name, source in sources
        if callable(getattr(type(source), "current_uid", None))
    ]
    found: dict[str, IndexedDocument] = {}
    offset: Any = None
    while owners:
        points, offset = await vectorstore.scroll(
            collection, limit=_PAGE, offset=offset, with_payload=list(_RECOVERED_FIELDS)
        )
        for point in points:
            payload = getattr(point, "payload", None) or {}
            uid = payload.get("document_id")
            if not isinstance(uid, str) or uid in found:
                continue
            for name, source in owners:
                if source.current_uid(uid, payload):
                    found[uid] = IndexedDocument(
                        fingerprint="",
                        metadata={
                            key: payload[key]
                            for key in _RECOVERED_FIELDS[1:]
                            if key in payload
                        },
                        source=name,
                    )
                    break
        if offset is None:
            break
    return found


async def refresh_registry(
    vectorstore: Any,
    scope: IndexScope,
    registry: dict[str, IndexedDocument] | None,
    sources: Sequence[tuple[str, Any]],
    signature: str,
) -> dict[str, IndexedDocument]:
    """Check the registry of ``scope`` against the store before a run.

    A missing registry is rebuilt from the store, one whose documents are no
    longer in the store is discarded, and whatever the run will therefore embed
    again is announced: it is the operator who pays for those calls.
    """
    where = f"collection '{scope.collection}', tenant '{scope.tenant}'"
    await ensure_collection(vectorstore, scope.collection)
    if registry is None:
        registry = await recover_registry(vectorstore, scope.collection, sources)
        logger.log(
            logging.WARNING if registry else logging.INFO,
            f"[indexing] No usable index registry for {where}: every document is "
            f"embedded and written again, replacing {len(registry)} already stored",
        )
    elif registry and await holds_nothing(vectorstore, scope.collection):
        logger.warning(
            f"[indexing] {len(registry)} documents are registered but the store has "
            f"none for {where}: every document is embedded and written again"
        )
        registry = {}
    outdated = sum(
        1
        for entry in registry.values()
        if entry.fingerprint and entry.signature != signature
    )
    if outdated:
        logger.warning(
            f"[indexing] Embedding or chunking settings changed for {where}: "
            f"{outdated} documents are embedded and written again"
        )
    return registry


@dataclass
class SourceReading:
    """What one source managed to read in a run."""

    name: str
    source: Any
    listed: int
    incomplete: str | None = None
    unread: set[str] = field(default_factory=set)

    @classmethod
    def of(cls, name: str, source: Any, listed: int) -> SourceReading:
        """Collect what ``source`` says about its last pass."""
        listing = getattr(source, "listing", None)
        incomplete = getattr(listing, "incomplete", None)
        unread = getattr(listing, "unread", None)
        return cls(
            name=name,
            source=source,
            listed=listed,
            incomplete=incomplete if isinstance(incomplete, str) else None,
            unread=set(unread) if isinstance(unread, (set, frozenset)) else set(),
        )

    @property
    def complete(self) -> bool:
        """Whether a document missing from this listing is really gone."""
        return self.incomplete is None and bool(self.listed or self.unread)


def plan_removals(
    registry: dict[str, IndexedDocument],
    listed: set[str],
    readings: Sequence[SourceReading],
) -> tuple[set[str], dict[str, int]]:
    """Split the documents nobody listed into removable and kept.

    Returns:
        The uids to delete, and how many were kept per source name.
    """
    remove: set[str] = set()
    kept: dict[str, int] = {}
    for uid, entry in registry.items():
        if uid in listed:
            continue
        mine = [reading for reading in readings if reading.name == entry.source]
        unread = {item for reading in mine for item in reading.unread}
        replacement = uid
        if not entry.fingerprint:
            for reading in mine:
                replacement = reading.source.current_uid(uid, entry.metadata) or uid
        if replacement != uid and (replacement in listed or replacement in unread):
            # The same document under a new uid: the old copy goes as soon as
            # the new one is in the store, and not before.
            written = registry.get(replacement)
            gone = written is not None and bool(written.fingerprint)
        else:
            gone = (
                uid not in unread
                and bool(mine)
                and all(reading.complete for reading in mine)
            )
        if gone:
            remove.add(uid)
        else:
            kept[entry.source] = kept.get(entry.source, 0) + 1
    return remove, kept


def report_kept(
    stats: IndexingStats, readings: Sequence[SourceReading], kept: dict[str, int]
) -> None:
    """Record and log which sources were not read to the end, and the effect."""
    stats.kept_documents = sum(kept.values())
    for reading in readings:
        count = kept.pop(reading.name, 0)
        reason = reading.incomplete
        if reason is None and count:
            reason = (
                "some documents are there but could not be read"
                if reading.listed or reading.unread
                else "it listed no documents"
            )
        if reason is None:
            continue
        stats.incomplete_sources[reading.name] = reason
        logger.warning(
            "[indexing] Source '%s' was not read completely (%s): %d documents it "
            "did not list stay in the index",
            reading.name,
            reason,
            count,
        )
    for name, count in kept.items():
        logger.warning(
            "[indexing] %d documents of source '%s' stay in the index: the source "
            "is not active, so it cannot say they were removed",
            count,
            name or "unknown",
        )


async def delete_documents(
    vectorstore: Any,
    collection: str,
    registry: dict[str, IndexedDocument],
    stale_ids: set[str],
    limit: int,
) -> int:
    """Delete documents from the store and forget them.

    One filtered delete per chunk of ids, not one round trip per document: a
    source emptied of thousands of files cost that many waited deletes. A failed
    chunk keeps its ids registered, so the next run retries them.

    Returns:
        Count of successfully deleted documents.
    """
    deleted = 0
    stale = sorted(stale_ids)
    chunks = [
        stale[at : at + DELETE_CHUNK] for at in range(0, len(stale), DELETE_CHUNK)
    ]
    results = await bounded_gather(
        (
            vectorstore.delete_documents(chunk, collection_name=collection)
            for chunk in chunks
        ),
        limit=limit,
        return_exceptions=True,
    )
    for chunk, outcome in zip(chunks, results, strict=True):
        if isinstance(outcome, BaseException):
            logger.warning(
                f"[indexing] Failed to delete {len(chunk)} stale documents: {outcome}"
            )
            continue
        for doc_id in chunk:
            registry.pop(doc_id, None)
        deleted += len(chunk)
    return deleted
