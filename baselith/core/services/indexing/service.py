"""
Document Indexing Service implementation.

Replaces legacy core/vectorstore/indexing.py with DI-based approach.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any

from baselith.core.config import get_processing_config, get_vectorstore_config
from baselith.core.models.domain import Document
from baselith.core.nlp import get_embedder
from baselith.core.observability import telemetry
from baselith.core.observability.logging import get_logger
from baselith.core.observability.metrics import (
    INDEXED_DOCUMENTS_GAUGE,
    INDEXED_DOCUMENTS_TOTAL,
    INDEXING_DURATION_SECONDS,
    INDEXING_RUNS_TOTAL,
)
from baselith.core.services.vectorstore import get_vectorstore_service
from baselith.core.utils.concurrency import bounded_gather

from ._batch import build_document, flush_index_batch
from .state import IndexedDocument, IndexingStats, IndexStateStore

logger = get_logger(__name__)

#: Document ids per filtered delete when clearing stale documents.
_STALE_DELETE_CHUNK = 500


class IndexingService:
    """
    Document indexing service.

    Provides incremental document indexing with:
    - Document source abstraction
    - Fingerprint-based change detection
    - VectorStore integration via DI
    - Optional GraphDB synchronization

    Example:
        ```python
        service = get_indexing_service()
        stats = await service.index_documents(incremental=True)
        print(f"Indexed {stats.new_documents} documents")
        ```
    """

    def __init__(
        self,
        vectorstore_service: Any = None,
        embedder: Any = None,
        config: Any = None,
    ) -> None:
        """
        Initialize IndexingService.

        Args:
            vectorstore_service: VectorStore service instance (uses global if None)
            embedder: Embedder instance (uses config default if None)
            config: VectorStore config (uses get_vectorstore_config() if None)
        """
        self._config = config or get_vectorstore_config()
        self._proc_config = get_processing_config()
        self._vectorstore = vectorstore_service
        self._embedder = embedder

        # Persistence handling through delegate
        self._store = IndexStateStore()
        self._indexed_items: dict[str, IndexedDocument] = {}
        self._state_loaded = False
        # Monotonic registry-mutation counter. Consumers (the chat doc-match
        # index) use it as an O(1) cache-invalidation token instead of
        # re-walking the whole registry per request. Bumped on every write:
        # batch flush, stale deletion, state reload.
        self._registry_version = 0

        logger.info(
            "IndexingService initialized with embedder=%s",
            self._config.embedding_model,
        )

    @property
    def indexed_documents(self) -> dict[str, IndexedDocument]:
        """
        Access the current registry of indexed documents.

        Returns:
            Dict[str, IndexedDocument]: Map of document IDs to their state.
        """
        return self._indexed_items

    @property
    def index_version(self) -> int:
        """Monotonic mutation counter over :attr:`indexed_documents`.

        Changes if and only if the registry may have changed; safe to use as
        a cheap cache-invalidation token by anything deriving state from the
        registry.
        """
        return self._registry_version

    @property
    def indexed_count(self) -> int:
        """
        Calculate the total number of documents in the index.

        Returns:
            int: The size of the index state.
        """
        return len(self._indexed_items)

    @property
    def vectorstore(self) -> Any:
        """Lazy load the vector store service."""
        if self._vectorstore is None:
            self._vectorstore = get_vectorstore_service()
        return self._vectorstore

    @property
    def embedder(self) -> Any:
        """Lazy load the configured embedder."""
        if self._embedder is None:
            self._embedder = get_embedder(self._config.embedding_model)
        return self._embedder

    async def index_documents(
        self,
        incremental: bool = True,
        sources: list[Any] | None = None,
    ) -> IndexingStats:
        """
        Index documents from configured sources.

        Args:
            incremental: If True, skip unchanged documents
            sources: Optional list of document sources (uses config if None)

        Returns:
            IndexingStats with results
        """
        start_time = time.perf_counter()
        stats = IndexingStats()

        # Load persisted state on first run
        await self._load_state()

        # Import here to avoid circular deps
        from baselith.core.doc_sources import (
            DocumentSourceError,
            create_document_sources,
        )

        # Get document sources
        if sources is None:
            try:
                sources_with_name = create_document_sources()
            except DocumentSourceError as exc:
                raise RuntimeError(
                    f"Invalid document source configuration: {exc}"
                ) from exc
        else:
            sources_with_name = [(s.__class__.__name__, s) for s in sources]

        if not sources_with_name:
            # Idle, not a fault: an indexing cycle ran with no document sources
            # configured (common when RAG/ingestion isn't set up). Runs on a
            # schedule, so WARNING here just floods; INFO keeps it discoverable
            # without alarming.
            logger.info("[indexing] No active document sources")
            return stats

        current_document_ids: set[str] = set()

        try:
            # Process each source
            for source_name, source in sources_with_name:
                source_stats = await self._process_source(
                    source_name,
                    source,
                    incremental,
                    current_document_ids,
                )
                stats.new_documents += source_stats.new_documents
                stats.skipped_documents += source_stats.skipped_documents
                stats.graph_writes += source_stats.graph_writes
                stats.per_origin[source_name] = source_stats.new_documents

        finally:
            # Close sources
            for source_name, source in sources_with_name:
                close = getattr(source, "close", None)
                if callable(close):
                    try:
                        import inspect

                        if inspect.iscoroutinefunction(close):
                            await close()
                        else:
                            close()
                    except Exception as e:
                        logger.warning(f"Error closing source {source_name}: {e}")

        # Clean up stale documents
        stale_ids = set(self._indexed_items.keys()) - current_document_ids
        if stale_ids:
            stats.deleted_documents = await self._delete_stale_documents(stale_ids)

        # Persist state to Redis
        await self._save_state()

        # Record metrics
        stats.duration_seconds = time.perf_counter() - start_time
        self._record_metrics(stats, incremental)

        logger.info(
            "[indexing] Completed: new=%d, skipped=%d, deleted=%d, duration=%.2fs",
            stats.new_documents,
            stats.skipped_documents,
            stats.deleted_documents,
            stats.duration_seconds,
        )

        return stats

    async def ingest_file(
        self,
        file_path: str,
        collection: str = "default",
        metadata: dict[str, Any] | None = None,
    ) -> IndexingStats:
        """
        Ingest a single file.

        Args:
            file_path: Path to the document file
            collection: Target collection name
            metadata: Optional document metadata

        Returns:
            IndexingStats with results
        """
        from pathlib import Path

        from baselith.core.doc_sources.filesystem import FilesystemDocumentSource

        raw_path = Path(file_path).expanduser()  # noqa: ASYNC240 - path resolution for the traversal guard, microseconds
        configured_root = getattr(self._proc_config, "documents_root", None)
        allowed_root: Path | None = None
        if isinstance(configured_root, (str, Path)):
            allowed_root = Path(configured_root).expanduser()  # noqa: ASYNC240 - path resolution for the traversal guard, microseconds
            if not allowed_root.is_absolute():
                allowed_root = (Path.cwd() / allowed_root).resolve()
            else:
                allowed_root = allowed_root.resolve()

        if raw_path.is_absolute():
            path = raw_path.resolve()
        elif allowed_root is not None:
            path = (allowed_root / raw_path).resolve()
        else:
            path = raw_path.resolve()

        # Reject path traversal and symlinks that escape the configured documents root.
        if allowed_root is not None:
            try:
                path.relative_to(allowed_root)
            except ValueError:
                raise ValueError(
                    f"Access denied: '{file_path}' is outside the allowed documents directory."
                ) from None

        # Use parent as root to satisfy security checks in FilesystemDocumentSource
        source = FilesystemDocumentSource(root=path.parent)

        item = await source.read_item(path)
        stats = IndexingStats()

        if item:
            if metadata:
                item.metadata.update(metadata)

            doc = build_document(item, self._config)
            if doc is not None:
                # flush_index_batch records tracked state + bumps stats on success.
                await self._flush_index_batch([(item, doc)], stats)

        return stats

    async def reindex_collection(
        self,
        collection_name: str,
        force: bool = False,
    ) -> IndexingStats:
        """
        Reindex a collection.

        Args:
            collection_name: Collection to reindex
            force: If True, reindex even if unchanged

        Returns:
            IndexingStats with results
        """
        # For now, this is equivalent to full indexing of active sources
        return await self.index_documents(incremental=not force)

    async def _process_source(
        self,
        source_name: str,
        source: Any,
        incremental: bool,
        current_document_ids: set[str],
    ) -> IndexingStats:
        """
        Ingest and index all items from a specific document source.

        Args:
            source_name: Identifier for logs/metrics.
            source: The DocumentSource instance.
            incremental: If True, check fingerprints before indexing.
            current_document_ids: Set to populate with discovered IDs.

        Returns:
            IndexingStats: Results for this specific source.
        """
        stats = IndexingStats()

        logger.info(f"[indexing] Processing source: {source_name}")

        # Accumulate documents and flush them in batches: one embedding pass +
        # one bulk upsert per batch instead of a round-trip per document.
        batch: list[tuple[Any, Document]] = []
        async for item in self._iter_source_items(source):
            current_document_ids.add(item.uid)

            # Check if document changed
            if incremental:
                prev = self._indexed_items.get(item.uid)
                if prev and prev.fingerprint == item.fingerprint:
                    stats.skipped_documents += 1
                    continue

            # A malformed item must not abort the whole source (per-item
            # resilience preserved from the pre-batch implementation).
            try:
                doc = build_document(item, self._config)
            except Exception as e:
                logger.error(f"[indexing] Failed to build document {item.uid}: {e}")
                continue
            if doc is None:
                continue
            batch.append((item, doc))
            if len(batch) >= self._config.index_batch_size:
                await self._flush_index_batch(batch, stats)
                batch = []

        await self._flush_index_batch(batch, stats)
        return stats

    async def _flush_index_batch(
        self, batch: list[tuple[Any, Document]], stats: IndexingStats
    ) -> None:
        """Index one accumulated batch (delegates to the batch helper)."""
        if not batch:
            return
        await flush_index_batch(
            vectorstore=self.vectorstore,
            embedder=self.embedder,
            collection_name=self._config.collection_name,
            batch=batch,
            indexed_items=self._indexed_items,
            stats=stats,
        )
        self._registry_version += 1

    async def _iter_source_items(self, source: Any) -> AsyncIterator[Any]:
        """
        Safely iterate over items from a source, supporting sync and async iterators.

        Args:
            source: The source to iterate.

        Yields:
            DocumentItem: Raw document items from the source.
        """
        import inspect

        items = source.iter_items()
        if inspect.isawaitable(items):
            items = await items

        if hasattr(items, "__aiter__"):
            async for item in items:
                yield item
        else:
            for item in items:
                yield item

    async def _delete_stale_documents(self, stale_ids: set[str]) -> int:
        """
        Remove documents from the vector store that are no longer in the sources.

        Args:
            stale_ids: Set of document IDs to remove.

        Returns:
            int: Count of successfully deleted documents.
        """
        deleted = 0

        # One filtered delete per chunk of ids, not one round trip per
        # document: a source emptied of thousands of files cost that many
        # waited deletes. A failed chunk keeps its ids registered, so the next
        # run retries them.
        stale_list = list(stale_ids)
        chunks = [
            stale_list[start : start + _STALE_DELETE_CHUNK]
            for start in range(0, len(stale_list), _STALE_DELETE_CHUNK)
        ]
        results = await bounded_gather(
            (self.vectorstore.delete_documents(chunk) for chunk in chunks),
            limit=self._config.index_max_concurrency,
            return_exceptions=True,
        )
        for chunk, outcome in zip(chunks, results, strict=True):
            if isinstance(outcome, BaseException):
                logger.warning(
                    f"[indexing] Failed to delete {len(chunk)} stale documents: "
                    f"{outcome}"
                )
                continue
            for doc_id in chunk:
                self._indexed_items.pop(doc_id, None)
            deleted += len(chunk)

        if deleted:
            self._registry_version += 1
            logger.info(f"[indexing] Deleted {deleted} stale documents")

        return deleted

    async def close(self) -> None:
        """Close resources held by the service."""
        await self._store.close()

    async def _load_state(self) -> None:
        """
        Fetch the previous indexing state from the persistence layer.
        """
        if self._state_loaded:
            return

        self._state_loaded = True
        self._indexed_items = await self._store.load_state()
        self._registry_version += 1

    async def _save_state(self) -> None:
        """
        Persist the current indexing state to the persistence layer.
        """
        await self._store.save_state(self._indexed_items)

    def _record_metrics(self, stats: IndexingStats, incremental: bool) -> None:
        """
        Update system metrics with the results of an indexing run.

        Args:
            stats: The calculated statistics.
            incremental: Whether the run was incremental or full.
        """
        mode_label = "incremental" if incremental else "full"

        INDEXING_RUNS_TOTAL.labels(mode=mode_label).inc()
        INDEXING_DURATION_SECONDS.labels(mode=mode_label).observe(
            stats.duration_seconds
        )

        if stats.new_documents > 0:
            telemetry.increment("indexing.new_documents", value=stats.new_documents)
            INDEXED_DOCUMENTS_TOTAL.inc(stats.new_documents)

        INDEXED_DOCUMENTS_GAUGE.set(self.indexed_count)


# Global instance
_indexing_service: IndexingService | None = None


def get_indexing_service() -> IndexingService:
    """Get or create the global IndexingService instance."""
    global _indexing_service
    if _indexing_service is None:
        _indexing_service = IndexingService()
    return _indexing_service
