"""
VectorStore Retrieval and Ranking Orchestrator.

Handles the two-stage retrieval process:
1. Vector similarity search across providers, merged with a keyword search when
   hybrid search is on.
2. Semantic re-ranking using cross-encoders.
"""

import asyncio
import hashlib
import json
import struct
import uuid
from collections.abc import Sequence
from typing import Any, Final

from baselith.core.context import get_current_tenant_id
from baselith.core.models.domain import Document, SearchResult
from baselith.core.observability.logging import get_logger
from baselith.core.services.vectorstore.chunking import PARENT_ID

logger = get_logger(__name__)


def _canonical(value: Any) -> Any:
    """Render ``value`` as something :func:`json.dumps` can order and compare.

    Only shapes whose identity is genuinely captured are handled — Pydantic
    models (every Qdrant filter is one) and sets. Anything else is left to
    ``json.dumps``, which raises ``TypeError``; the caller turns that into a
    cache *miss*. Falling back to ``repr`` here would be worse than useless:
    the default ``repr`` carries a memory address, so equal filters would key
    differently within one process, and an object that defines ``__repr__``
    without covering every field could make different filters key the same.

    Args:
        value: Object encountered while canonicalizing the cache key.

    Returns:
        A JSON-encodable stand-in for ``value``.

    Raises:
        TypeError: When the object has no faithful representation.
    """
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dump(mode="json")
    if isinstance(value, (set, frozenset)):
        return sorted(str(item) for item in value)
    raise TypeError(f"no stable cache representation for {type(value).__name__}")


def _search_cache_key(
    *,
    collection_name: str,
    tenant_id: str | None,
    retrieval_limit: int,
    query_vector: Sequence[float],
    rerank: bool,
    query_text: str | None,
    provider_kwargs: dict[str, Any],
    generation: str = "",
    hybrid: bool = False,
) -> str | None:
    """Key the search cache on every input that can change the result rows.

    The previous key hashed the query vector's **first ten components** and
    omitted the provider kwargs entirely, so two distinct embeddings sharing a
    head collided, and one vector searched with and without a ``document_id``
    restriction shared a single entry for the whole TTL. ``query_text`` matters
    too, but only when ``rerank`` or ``hybrid`` is on: those are the paths where
    it changes the rows, and folding it in unconditionally would split entries
    that are genuinely identical.

    Args:
        collection_name: Collection being searched.
        tenant_id: Ambient tenant, already enforced on the query itself.
        retrieval_limit: Row count actually requested from the provider.
        query_vector: The full query embedding.
        rerank: Whether the cross-encoder stage will reorder the rows.
        query_text: Question driving that re-ranking stage, if any.
        provider_kwargs: Everything else forwarded to the provider, filters
            included.
        generation: The (tenant, collection) write generation (see
            :meth:`SearchOrchestrator.invalidate`). An index or delete moves
            it, so every entry cached before the write stops matching.
        hybrid: Whether a keyword ranking is merged in.

    Returns:
        A stable cache key, or ``None`` when an argument has no faithful
        representation — in which case the caller skips the cache rather than
        risk serving another query's rows.
    """
    digest = hashlib.sha256()
    try:
        components = [float(component) for component in query_vector]
        digest.update(struct.pack(f"<{len(components)}d", *components))
        digest.update(
            json.dumps(
                provider_kwargs, sort_keys=True, default=_canonical, ensure_ascii=False
            ).encode("utf-8")
        )
        if (rerank or hybrid) and query_text is not None:
            digest.update(query_text.encode("utf-8"))
    except (TypeError, ValueError, struct.error) as exc:
        logger.debug(f"Search cache disabled for this call — unkeyable input: {exc}")
        return None
    fingerprint = digest.hexdigest()[:32]
    return (
        f"{collection_name}:{tenant_id}:{retrieval_limit}:{fingerprint}"
        f":rr={rerank}:g={generation}" + (":hy" if hybrid else "")
    )


def _generation_cache_key(collection_name: str, tenant_id: str | None) -> str:
    """Search-cache key of one (tenant, collection)'s shared write generation."""
    return f"gen:{collection_name}:{tenant_id}"


#: Shortest lifetime of a shared generation token. It must outlive every
#: entry cached under the generation it replaced (``search_cache_ttl``, 300 s
#: by default): when the token expires the generation reads as "none" again,
#: which is only safe once nothing cached under "none" can still be alive.
_GENERATION_TTL_FLOOR = 24 * 3600


#: Chunks read per passage wanted: a full passage holds about six, and all of them
#: may match the same question.
CHUNKS_PER_PASSAGE: Final = 6

#: Cache writes allowed in flight at once per orchestrator; beyond it a search
#: awaits its own write rather than queueing another.
_MAX_PENDING_CACHE_WRITES = 64


class SearchOrchestrator:
    """
    Orchestrates search retrieval and re-ranking phases.
    """

    def __init__(
        self, config: Any, provider: Any, search_cache: Any | None = None
    ) -> None:
        self.config = config
        self.provider = provider
        self.search_cache = search_cache
        self._search_cache_enabled = getattr(self.config, "search_cache_enabled", True)
        self._search_cache_ttl = getattr(self.config, "search_cache_ttl", 300)
        # Cache writes run after the rows are returned; this is the set of the
        # ones still in flight (see ``_store_in_cache``).
        self._cache_writes: set[asyncio.Task[None]] = set()
        # Rows whose write has not landed yet, by key: a repeat of the same
        # search is answered from here instead of searching again (read your
        # own writes).
        self._pending_entries: dict[str, list[dict[str, Any]]] = {}
        self._max_pending_cache_writes = _MAX_PENDING_CACHE_WRITES
        # Writes this process made, per (tenant, collection): part of every
        # search-cache key, so an index or delete here invalidates even when
        # the shared cache is unreachable (the read-your-writes rows above
        # live in this process too).
        self._local_generations: dict[tuple[str | None, str], int] = {}
        # Collections seen to hold hierarchical chunks: read deeper at once.
        self._passage_collections: set[str] = set()

    async def _generation(self, collection_name: str, tenant_id: str | None) -> str:
        """The current write generation of (tenant, collection), for the key.

        Combines this process's counter with the token shared through the
        search cache, so a write on any worker invalidates every worker's
        entries. A cache that cannot be read counts as "no shared token".
        """
        local = self._local_generations.get((tenant_id, collection_name), 0)
        shared: Any = None
        if self.search_cache is not None:
            try:
                shared = await self.search_cache.get(
                    _generation_cache_key(collection_name, tenant_id)
                )
            except Exception as exc:
                logger.debug(f"Search cache generation unreadable: {exc}")
        token = shared if isinstance(shared, str) else ""
        return f"{local}.{token}"

    async def invalidate(self, collection_name: str | None = None) -> None:
        """Make every cached search of (current tenant, collection) stale.

        Called after an index or a delete. Moves the generation folded into
        the search-cache key: this process's counter at once, and a fresh
        random token in the search cache for the other workers (a token, not
        an increment, so two concurrent writes cannot land on the same
        value). Old entries are never served again and expire on their TTL.
        A failed shared write only logs: the cache is best-effort, and this
        worker's own counter has moved regardless.

        Args:
            collection_name: The collection written to (configured default
                when ``None``).
        """
        collection_name = collection_name or self.config.collection_name
        tenant_id = get_current_tenant_id()
        slot = (tenant_id, collection_name)
        self._local_generations[slot] = self._local_generations.get(slot, 0) + 1
        if self.search_cache is None or not self._search_cache_enabled:
            return
        try:
            ttl = max(_GENERATION_TTL_FLOOR, 2 * int(self._search_cache_ttl))
        except (TypeError, ValueError):
            ttl = _GENERATION_TTL_FLOOR
        try:
            # The "g-" prefix keeps the token a string through the cache's
            # JSON round trip (an all-digit hex token would come back an int).
            await self.search_cache.set(
                _generation_cache_key(collection_name, tenant_id),
                f"g-{uuid.uuid4().hex}",
                ttl=ttl,
            )
        except Exception as exc:
            logger.warning(f"Search cache invalidation not shared: {exc}")

    async def search(
        self,
        query_vector: Sequence[float],
        k: int | None = None,
        collection_name: str | None = None,
        use_cache: bool = True,
        query_text: str | None = None,
        rerank: bool = False,
        **kwargs: Any,
    ) -> Sequence[SearchResult]:
        """
        Perform a vector similarity search with tenant isolation and optional re-ranking.
        """
        collection_name = collection_name or self.config.collection_name
        k = k or self.config.search_limit
        tenant_id = get_current_tenant_id()

        # Enforce multi-tenancy filter.
        kwargs["tenant_id"] = tenant_id

        # Determine retrieval depth: fetch more if we plan to re-rank.
        retrieval_limit = k
        if rerank and query_text:
            retrieval_limit = max(k * 3, 20)

        lexical = None
        if query_text and getattr(self.config, "hybrid_search", False) is True:
            from baselith.core.services.vectorstore._hybrid import hybrid_store

            lexical = await hybrid_store(self.provider, collection_name)

        cache_key = None
        if use_cache and self.search_cache and self._search_cache_enabled:
            cache_key = _search_cache_key(
                collection_name=collection_name,
                tenant_id=tenant_id,
                retrieval_limit=retrieval_limit,
                query_vector=query_vector,
                rerank=rerank,
                query_text=query_text,
                provider_kwargs=kwargs,
                generation=await self._generation(collection_name, tenant_id),
                hybrid=lexical is not None,
            )

        if cache_key is not None and self.search_cache is not None:
            cached_results = await self.search_cache.get(cache_key)
            if cached_results is None:
                cached_results = self._pending_entries.get(cache_key)
            if cached_results is not None:
                logger.debug(f"Search cache hit for key {cache_key[:20]}...")
                return [
                    SearchResult(**res) if isinstance(res, dict) else res
                    for res in cached_results
                ]

        try:
            # 1. First stage: retrieval, by vector and (hybrid) by keyword.
            reranking = bool(rerank and query_text)
            deep = k * CHUNKS_PER_PASSAGE
            known = not reranking and collection_name in self._passage_collections
            depth = deep if known else retrieval_limit
            query = (collection_name, query_vector, query_text)
            search_results, complete = await self._candidates(
                lexical, *query, depth, **kwargs
            )
            passages = any(PARENT_ID in r.document.metadata for r in search_results)
            if passages:
                from baselith.core.services.vectorstore.parent_chunks import (
                    distinct_passages,
                    expand_results,
                )

                self._passage_collections.add(collection_name)
                # Several small chunks of one passage make one result, so the
                # rows asked for may not fill the answer.
                if (
                    not reranking
                    and not known
                    and len(search_results) >= depth
                    and distinct_passages(search_results) < k
                ):
                    search_results, complete = await self._candidates(
                        lexical, *query, deep, **kwargs
                    )
            elif known:
                search_results = search_results[:retrieval_limit]

            # 2. Second stage: Cross-encoder re-ranking.
            if reranking and query_text and search_results:
                try:
                    from baselith.core.services.retrieval.reranker import get_reranker

                    reranker = get_reranker()
                    search_results = await reranker.rerank(
                        query=query_text,
                        results=search_results,
                        top_k=len(search_results) if passages else k,
                    )
                except Exception as e:
                    logger.warning(
                        f"Re-ranking failed, falling back to original vector scores: {e}"
                    )
                    if not passages:
                        search_results = search_results[:k]

            # 3. Hierarchical chunks: the passage takes the place of its chunk.
            if passages:

                async def fetch(point_ids: list[int | str]) -> Any:
                    return await self.provider.retrieve(
                        collection_name=collection_name,
                        point_ids=point_ids,
                        tenant_id=tenant_id,
                    )

                search_results, readable = await expand_results(
                    search_results, k, tenant_id=tenant_id, fetch=fetch
                )
                complete = complete and readable

            # Update cache with final results.
            if (
                use_cache
                and self.search_cache
                and self._search_cache_enabled
                and search_results
                and cache_key
                and complete  # not a search that lost its keywords or a passage
            ):
                await self._store_in_cache(cache_key, search_results)

            return search_results

        except Exception as e:
            logger.error(f"Search operation failed: {e}")
            from baselith.core.services.vectorstore.exceptions import VectorStoreError

            raise VectorStoreError(f"Search failed: {e}") from e

    async def _candidates(
        self,
        lexical: Any | None,
        collection_name: str,
        query_vector: Sequence[float],
        query_text: str | None,
        limit: int,
        **kwargs: Any,
    ) -> tuple[list[SearchResult], bool]:
        """Read ``limit`` rows; the flag is False when the keyword half is missing."""
        complete = True
        if lexical is not None and query_text:
            from baselith.core.services.vectorstore._hybrid import hybrid_search

            hits, complete = await hybrid_search(
                lexical, collection_name, query_vector, query_text, limit, **kwargs
            )
        else:
            hits = await self.provider.search(
                collection_name=collection_name,
                query_vector=query_vector,
                limit=limit,
                **kwargs,
            )
        results = []
        for hit in hits:
            payload = getattr(hit, "payload", {}) or {}
            doc = Document(
                id=payload.get("document_id", str(getattr(hit, "id", ""))),
                content=payload.get("text", payload.get("chunk_body", "")),
                metadata=payload,
                vector=getattr(hit, "vector", None),
            )
            results.append(SearchResult(document=doc, score=getattr(hit, "score", 0.0)))
        return results, complete

    async def _store_in_cache(
        self, cache_key: str, search_results: Sequence[SearchResult]
    ) -> None:
        """Write the rows to the search cache without making the caller wait.

        The caller already holds its answer; with a Redis-backed cache the write
        is a network round trip it would otherwise sit through on every miss.
        The write runs as a tracked task (the caller's context, so the cache
        keeps scoping the entry to the caller's tenant). A burst the cache
        cannot keep up with is bounded: past
        ``_max_pending_cache_writes`` in flight, the write is awaited inline, so
        a slow cache slows requests down instead of growing a queue. A failed
        write only logs; the cache is best-effort. Until the write lands the
        rows are readable from ``_pending_entries``, so a repeat of the search
        in that window is still a cache hit.
        """
        try:
            serializable = [sr.model_dump() for sr in search_results]
        except Exception as cache_err:
            logger.debug(f"Search result caching failed: {cache_err}")
            return
        if len(self._cache_writes) >= self._max_pending_cache_writes:
            await self._write_cache_entry(cache_key, serializable)
            return
        self._pending_entries[cache_key] = serializable
        task = asyncio.get_running_loop().create_task(
            self._write_cache_entry(cache_key, serializable),
            name="search-cache-write",
        )
        self._cache_writes.add(task)

        def _landed(finished: asyncio.Task[None]) -> None:
            # Also runs when the task is cancelled before it ever started, so a
            # stale row can never outlive the write that was meant to expire it.
            self._cache_writes.discard(finished)
            self._pending_entries.pop(cache_key, None)

        task.add_done_callback(_landed)

    async def _write_cache_entry(
        self, cache_key: str, serializable: list[dict[str, Any]]
    ) -> None:
        try:
            if self.search_cache is not None:
                await self.search_cache.set(
                    cache_key, serializable, ttl=self._search_cache_ttl
                )
        except Exception as cache_err:
            logger.debug(f"Search result caching failed: {cache_err}")

    async def drain_cache_writes(self) -> None:
        """Wait for the cache writes still in flight (shutdown, tests)."""
        while self._cache_writes:
            await asyncio.gather(*tuple(self._cache_writes), return_exceptions=True)
