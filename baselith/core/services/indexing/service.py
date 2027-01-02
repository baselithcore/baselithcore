"""
Document Indexing Service implementation.

Replaces legacy core/vectorstore/indexing.py with DI-based approach.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

from baselith.core.config import get_processing_config, get_vectorstore_config
from baselith.core.context import get_current_tenant_id, get_tenant_or_default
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

from ._batch import build_document, flush_index_batch
from .state import IndexedDocument, IndexingStats, IndexScope, IndexStateStore

logger = get_logger(__name__)

#: Name the document source registry gives the source ``ingest_file`` reads with.
_FILE_SOURCE = "filesystem"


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
        # One registry per tenant and collection: what one tenant has indexed
        # says nothing about another's copy of the same document.
        self._registries: dict[IndexScope, dict[str, IndexedDocument]] = {}
        # Registries a run has checked against the store; ``ingest_file`` alone
        # leaves one that names only the files it was given.
        self._checked: set[IndexScope] = set()
        # Monotonic registry-mutation counter. Consumers (the chat doc-match
        # index) use it as an O(1) cache-invalidation token instead of
        # re-walking the whole registry per request. Bumped on every write:
        # batch flush, stale deletion, state reload.
        self._registry_version = 0

        logger.info(
            "IndexingService initialized with embedder=%s",
            self._config.embedding_model,
        )

    def _scope(self) -> IndexScope:
        """The registry the current tenant writes to."""
        return IndexScope(
            get_tenant_or_default(),
            str(self._config.provider),
            str(self._config.collection_name),
        )

    @property
    def _indexed_items(self) -> dict[str, IndexedDocument]:
        return self._registries.setdefault(self._scope(), {})

    @property
    def indexed_documents(self) -> dict[str, IndexedDocument]:
        """
        Access the current tenant's registry of indexed documents.

        Returns:
            Dict[str, IndexedDocument]: Map of document IDs to their state;
            empty until this process has run an indexing pass for the tenant.
        """
        return self._registries.get(self._scope(), {})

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
            int: The size of the index state, all tenants together.
        """
        return sum(len(registry) for registry in self._registries.values())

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
        Index documents from configured sources, for the current tenant.

        A document is skipped only if it is unchanged *and* was written with the
        current embedding and chunking settings. It is removed only when the
        source it came from was read to the end without listing it.

        Args:
            incremental: If True, skip unchanged documents
            sources: Optional list of document sources (uses config if None)

        Returns:
            IndexingStats with results
        """
        start_time = time.perf_counter()
        stats = IndexingStats()

        # Refused here under strict isolation, before anything is embedded.
        get_current_tenant_id()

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
            await self._load_state()
            # Idle, not a fault: an indexing cycle ran with no document sources
            # configured (common when RAG/ingestion isn't set up). Runs on a
            # schedule, so WARNING here just floods; INFO keeps it discoverable
            # without alarming.
            logger.info("[indexing] No active document sources")
            return stats

        from ._reconcile import SourceReading, plan_removals, report_kept
        from ._sources import close_source

        current_document_ids: set[str] = set()
        readings: list[SourceReading] = []

        try:
            await self._load_state(sources_with_name)
            # Process each source
            for source_name, source in sources_with_name:
                listed_before = len(current_document_ids)
                source_stats = await self._process_source(
                    source_name,
                    source,
                    incremental,
                    current_document_ids,
                )
                stats.new_documents += source_stats.new_documents
                stats.skipped_documents += source_stats.skipped_documents
                stats.failed_documents += source_stats.failed_documents
                stats.graph_writes += source_stats.graph_writes
                stats.per_origin[source_name] = source_stats.new_documents
                listed = len(current_document_ids) - listed_before
                readings.append(SourceReading.of(source_name, source, listed))

        finally:
            for source_name, source in sources_with_name:
                await close_source(source_name, source)

        # Clean up stale documents
        stale_ids, kept = plan_removals(
            self._indexed_items, current_document_ids, readings
        )
        report_kept(stats, readings, kept)
        if stale_ids:
            stats.deleted_documents = await self._delete_stale_documents(stale_ids)

        # Persist state to Redis
        await self._save_state()

        # Record metrics
        stats.duration_seconds = time.perf_counter() - start_time
        self._record_metrics(stats, incremental)

        logger.info(
            "[indexing] Completed: new=%d, skipped=%d, deleted=%d, kept=%d, "
            "failed=%d, duration=%.2fs",
            stats.new_documents,
            stats.skipped_documents,
            stats.deleted_documents,
            stats.kept_documents,
            stats.failed_documents,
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
        from baselith.core.doc_sources.filesystem import FilesystemDocumentSource

        from ._sources import resolve_document_path

        path, root = resolve_document_path(
            file_path, getattr(self._proc_config, "documents_root", None)
        )
        # The configured root, as in a full run: a document's id comes from its
        # path under the root, and both ways in must give the file the same one.
        source = FilesystemDocumentSource(root=root or path.parent)

        item = await source.read_item(path)
        stats = IndexingStats()

        if item:
            if metadata:
                item.metadata.update(metadata)

            doc = build_document(item, self._config)
            if doc is not None:
                # flush_index_batch records tracked state + bumps stats on success.
                await self._flush_index_batch([(item, doc)], stats, _FILE_SOURCE)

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
        signature = self._signature()

        logger.info(f"[indexing] Processing source: {source_name}")

        # Accumulate documents and flush them in batches: one embedding pass +
        # one bulk upsert per batch instead of a round-trip per document.
        batch: list[tuple[Any, Document]] = []
        from ._sources import iter_source_items

        async for item in iter_source_items(source):
            if item.uid in current_document_ids:
                # Writing it would replace the other document, on every run.
                logger.warning(
                    f"[indexing] Document id {item.uid} listed twice; only the "
                    "first document with it is indexed"
                )
                continue
            current_document_ids.add(item.uid)

            # Check if document changed
            if incremental:
                prev = self._indexed_items.get(item.uid)
                if (
                    prev
                    and prev.fingerprint == item.fingerprint
                    and prev.signature == signature
                ):
                    stats.skipped_documents += 1
                    continue

            # A malformed item must not abort the whole source (per-item
            # resilience preserved from the pre-batch implementation).
            try:
                doc = build_document(item, self._config)
            except Exception as e:
                logger.error(f"[indexing] Failed to build document {item.uid}: {e}")
                stats.failed_documents += 1
                continue
            if doc is None:
                continue
            batch.append((item, doc))
            if len(batch) >= self._config.index_batch_size:
                await self._flush_index_batch(batch, stats, source_name)
                batch = []

        await self._flush_index_batch(batch, stats, source_name)
        return stats

    async def _flush_index_batch(
        self, batch: list[tuple[Any, Document]], stats: IndexingStats, source: str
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
            source=source,
            signature=self._signature(),
        )
        self._registry_version += 1

    def _signature(self) -> str:
        from ._reconcile import index_signature

        return index_signature(self._config)

    async def _delete_stale_documents(self, stale_ids: set[str]) -> int:
        """
        Remove documents from the vector store that are no longer in the sources.

        Args:
            stale_ids: Set of document IDs to remove.

        Returns:
            int: Count of successfully deleted documents.
        """
        from ._reconcile import delete_documents

        deleted = await delete_documents(
            self.vectorstore,
            self._config.collection_name,
            self._indexed_items,
            stale_ids,
            self._config.index_max_concurrency,
        )
        if deleted:
            self._registry_version += 1
            logger.info(f"[indexing] Deleted {deleted} stale documents")
        return deleted

    async def close(self) -> None:
        """Close resources held by the service."""
        await self._store.close()

    async def _load_state(self, sources: Sequence[tuple[str, Any]] = ()) -> None:
        """
        Bring the current tenant's registry up to date before a run.

        Read again on every run, because another worker may have indexed in the
        meantime, then checked against the store.

        Args:
            sources: The run's ``(name, source)`` pairs; without any there is
                nothing to index and the store is left alone.
        """
        scope = self._scope()
        known = self._registries.get(scope)
        registry = await self._store.load_state(scope)
        if registry is None and (scope in self._checked or not sources):
            registry = known
        if sources:
            from ._reconcile import refresh_registry

            registry = await refresh_registry(
                self.vectorstore, scope, registry, sources, self._signature()
            )
            self._checked.add(scope)
        if registry is not None and registry != known:
            self._registries[scope] = registry
            self._registry_version += 1

    async def _save_state(self) -> None:
        """
        Persist the current tenant's registry to the persistence layer.
        """
        await self._store.save_state(self._scope(), self._indexed_items)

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
