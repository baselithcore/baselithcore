"""
Qdrant provider implementation.
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from qdrant_client import AsyncQdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    HasIdCondition,
    MatchValue,
    PayloadSchemaType,
    PointStruct,
    VectorParams,
)

from baselith.core.observability.logging import get_logger
from baselith.core.resilience.circuit_breaker import get_circuit_breaker
from baselith.core.resilience.retry import retry
from baselith.core.services.vectorstore._dimension import (
    EmbeddingDimensionMismatchError,
    assert_qdrant_dimension,
)
from baselith.core.services.vectorstore.exceptions import VectorStoreError
from baselith.core.services.vectorstore.providers._qdrant_lexical import (
    QdrantLexicalMixin,
    lexical_collection_options,
)
from baselith.core.services.vectorstore.providers._qdrant_options import (
    apply_search_defaults,
    collection_options,
)
from baselith.core.services.vectorstore.providers._qdrant_queries import (
    is_missing_collection as _is_missing_collection,
)
from baselith.core.services.vectorstore.providers._qdrant_queries import (
    scope_filter_to_tenant,
)

logger = get_logger(__name__)

# Payload fields injected on every point and filtered on every query
# (tenant isolation, per-document operations). Without keyword payload
# indexes Qdrant degrades to scanning as collections grow.
_INDEXED_PAYLOAD_FIELDS = ("tenant_id", "document_id")
#: Points per upsert request (see ``QdrantProvider.upsert``).
_UPSERT_BATCH = 256


class QdrantProvider(QdrantLexicalMixin):
    """Qdrant vector store provider."""

    def __init__(
        self,
        host: str = "localhost",
        port: int = 6333,
        grpc_port: int | None = None,
        prefer_grpc: bool = False,
        mode: str = "server",
        path: str | None = None,
        api_key: str | None = None,
        https: bool = False,
        timeout: float | None = None,
    ):
        """
        Initialize Qdrant provider.

        Args:
            host: Qdrant host
            port: Qdrant HTTP port
            grpc_port: Qdrant gRPC port (optional)
            prefer_grpc: Whether to prefer gRPC over HTTP
            mode: Operation mode ('server' or 'embedded')
            path: Persistence path for embedded mode (default: ":memory:")
            api_key: API key for managed/remote Qdrant (None for local)
            https: Use TLS for the REST endpoint (managed Qdrant requires it)
            timeout: Request deadline in seconds; without it a hung Qdrant
                stalls callers despite the retry/breaker wrappers (None keeps
                the library default)
        """
        super().__init__()
        self.host = host
        self.port = port
        self.grpc_port = grpc_port
        self.prefer_grpc = prefer_grpc
        self.mode = mode
        self.path = path

        try:
            if mode == "embedded":
                # `location` is a URL to qdrant_client: anything but
                # ":memory:" is dialled as a remote host, so an on-disk
                # embedded store passed there becomes a client for the
                # server "/app/data/qdrant" ("Name or service not known").
                # Persistence goes through `path`; only the in-memory mode
                # uses `location`.
                if path:
                    self.client = AsyncQdrantClient(path=path)
                    location = path
                else:
                    location = ":memory:"
                    self.client = AsyncQdrantClient(location=location)
                logger.info(
                    f"Initialized Qdrant provider in embedded mode (location={location})"
                )
            else:
                self.client = AsyncQdrantClient(
                    host=host,
                    port=port,
                    grpc_port=grpc_port,  # type: ignore[arg-type]
                    prefer_grpc=prefer_grpc,
                    api_key=api_key,
                    https=https,
                    timeout=timeout,  # type: ignore[arg-type]
                )
                logger.info(f"Initialized Qdrant provider at {host}:{port}")
        except Exception as e:
            logger.error(f"Failed to initialize Qdrant client: {e}")
            raise VectorStoreError(f"Qdrant initialization failed: {e}") from e

    @get_circuit_breaker("vectorstore")
    @retry(max_attempts=3, exponential_base=2.0)
    async def create_collection(
        self, collection_name: str, vector_size: int, **kwargs: Any
    ) -> None:
        """
        Create a Qdrant collection.

        Args:
            collection_name: Name of the collection
            vector_size: Dimension of vectors
            **kwargs: Additional parameters (distance, on_disk_payload, etc.)
        """
        try:
            # Check if collection already exists to avoid 409 Conflict
            if await self.collection_exists(collection_name):
                logger.info(f"Collection '{collection_name}' already exists.")
                # Width must match the config (never auto-dropped); then the
                # upgrade path adds payload indexes older collections lack.
                await assert_qdrant_dimension(self.client, collection_name, vector_size)
                await self._ensure_payload_indexes(collection_name)
                return

            distance = kwargs.get("distance", Distance.COSINE)
            on_disk_payload = kwargs.get("on_disk_payload", True)
            lexical = lexical_collection_options() if self.wants_lexical(kwargs) else {}

            await self.client.create_collection(
                collection_name=collection_name,
                vectors_config=VectorParams(size=vector_size, distance=distance),
                on_disk_payload=on_disk_payload,
                **collection_options(),  # opt-in scalar quantization
                **lexical,
            )
            self._remember_lexical(collection_name, bool(lexical))
            await self._ensure_payload_indexes(collection_name)
            logger.info(
                f"Created collection '{collection_name}' with size {vector_size}"
            )
        except EmbeddingDimensionMismatchError:
            raise
        except Exception as e:
            # Handle possible race condition
            if "already exists" in str(e).lower() or "409" in str(e):
                logger.info(
                    f"Collection '{collection_name}' already exists (handled conflict)."
                )
                return
            logger.error(f"Failed to create collection '{collection_name}': {e}")
            raise VectorStoreError(f"Collection creation failed: {e}") from e

    async def _ensure_payload_indexes(self, collection_name: str) -> None:
        """
        Create keyword payload indexes for the fields every query filters on.

        Best-effort and idempotent: a missing index is a performance issue,
        not a correctness one, so failures are logged and never raised.
        """
        for field in _INDEXED_PAYLOAD_FIELDS:
            try:
                await self.client.create_payload_index(
                    collection_name=collection_name,
                    field_name=field,
                    field_schema=PayloadSchemaType.KEYWORD,
                )
            except Exception as e:
                if "already exists" not in str(e).lower():
                    logger.warning(
                        f"Could not create payload index '{field}' "
                        f"on '{collection_name}': {e}"
                    )

    @get_circuit_breaker("vectorstore")
    @retry(max_attempts=3, exponential_base=2.0)
    async def upsert(
        self, collection_name: str, points: list[dict[str, Any]], **kwargs: Any
    ) -> None:
        """
        Upsert points into Qdrant collection.

        Args:
            collection_name: Name of the collection
            points: List of dicts with 'id', 'vector', 'payload'
            **kwargs: ``wait`` (default ``True``) and ``batch_size``, the
                number of points per request (default 256).

        The points go out in slices rather than as one request. One request
        for a 2,000-chunk indexing batch is a 47 MB body, built and serialised
        in a single uninterrupted half second on the event loop, and above the
        32 MB a Qdrant server accepts by default. A slice that fails leaves the
        earlier ones written: point ids are deterministic, so the retry (or the
        caller's per-document fallback) overwrites them.
        """
        try:
            wait = kwargs.get("wait", True)
            batch_size = max(int(kwargs.get("batch_size") or _UPSERT_BATCH), 1)
            points = await self.points_to_store(collection_name, points)

            for start in range(0, max(len(points), 1), batch_size):
                await self.client.upsert(
                    collection_name=collection_name,
                    points=[
                        PointStruct(
                            id=point["id"],
                            vector=point["vector"],
                            payload=point.get("payload", {}),
                        )
                        for point in points[start : start + batch_size]
                    ],
                    wait=wait,
                )
            logger.debug(f"Upserted {len(points)} points to '{collection_name}'")
        except Exception as e:
            self.forget_lexical(collection_name)
            logger.error(f"Failed to upsert points to '{collection_name}': {e}")
            raise VectorStoreError(f"Upsert failed: {e}") from e

    @get_circuit_breaker("vectorstore")
    @retry(max_attempts=3, exponential_base=2.0)
    async def search(
        self,
        collection_name: str,
        query_vector: Sequence[float],
        limit: int = 10,
        **kwargs: Any,
    ) -> list[Any]:
        """
        Search for similar vectors in Qdrant.

        Args:
            collection_name: Name of the collection
            query_vector: Query vector
            limit: Maximum number of results
            **kwargs: Additional parameters (score_threshold, filter, etc.)

        Returns:
            List of search results (ScoredPoint objects)
        """
        try:
            tenant_id = kwargs.pop("tenant_id", None)
            query_filter = kwargs.pop("query_filter", kwargs.pop("filter", None))

            if tenant_id:
                query_filter = scope_filter_to_tenant(query_filter, tenant_id)

            if query_filter:
                kwargs["query_filter"] = query_filter

            response = await self.client.query_points(
                collection_name=collection_name,
                query=list(query_vector),
                limit=limit,
                **apply_search_defaults(kwargs),  # opt-in hnsw_ef
            )
            logger.debug(
                f"Search in '{collection_name}' returned {len(response.points)} results"
            )
            hits: list[Any] = response.points
            return hits
        except Exception as e:
            if _is_missing_collection(e):
                # A search against a not-yet-created collection is not a
                # failure: it simply has no data. Return empty instead of
                # raising so the @retry wrapper doesn't storm 3× (and emit a
                # cascade of ERROR logs) on a permanent 404.
                logger.debug(
                    f"Search in '{collection_name}' skipped: collection absent"
                )
                return []
            logger.error(f"Search in '{collection_name}' failed: {e}")
            raise VectorStoreError(f"Search failed: {e}") from e

    @get_circuit_breaker("vectorstore")
    @retry(max_attempts=3, exponential_base=2.0)
    async def query_points(
        self,
        collection_name: str,
        query_vector: Sequence[float],
        limit: int = 10,
        **kwargs: Any,
    ) -> Any:
        """
        Execute a raw Qdrant query while still enforcing tenant isolation.

        Body in ``_qdrant_queries`` (module size cap).
        """
        from baselith.core.services.vectorstore.providers._qdrant_queries import (
            query_points_impl,
        )

        return await query_points_impl(
            self, collection_name, query_vector, limit, **kwargs
        )

    @get_circuit_breaker("vectorstore")
    @retry(max_attempts=3, exponential_base=2.0)
    async def query_points_groups(
        self,
        collection_name: str,
        query_vector: Sequence[float],
        group_by: str,
        limit: int = 10,
        group_size: int = 1,
        **kwargs: Any,
    ) -> Any:
        """
        Grouped vector query with tenant isolation.

        Returns the best ``group_size`` chunks for each of the top ``limit``
        groups (e.g. documents) in ONE round trip — the batched alternative
        to issuing one filtered query per document. Body in
        ``_qdrant_queries`` (module size cap).
        """
        from baselith.core.services.vectorstore.providers._qdrant_queries import (
            query_points_groups_impl,
        )

        return await query_points_groups_impl(
            self, collection_name, query_vector, group_by, limit, group_size, **kwargs
        )

    @get_circuit_breaker("vectorstore")
    @retry(max_attempts=3, exponential_base=2.0)
    async def retrieve(
        self, collection_name: str, point_ids: list[int | str], **kwargs: Any
    ) -> list[Any]:
        """
        Retrieve points by ID from Qdrant.

        Args:
            collection_name: Name of the collection
            point_ids: List of point IDs to retrieve
            **kwargs: Additional parameters

        Returns:
            List of points (Record objects)
        """
        try:
            tenant_id = kwargs.pop("tenant_id", None)

            if tenant_id:
                scroll_filter = Filter(
                    must=[
                        # A fresh list takes the element type the installed
                        # client declares for ``has_id``, which has changed
                        # between releases; a pre-typed variable would pin
                        # one of them, and list is invariant.
                        HasIdCondition(has_id=list(point_ids)),
                        FieldCondition(
                            key="tenant_id", match=MatchValue(value=tenant_id)
                        ),
                    ]
                )
                response_scroll, _ = await self.client.scroll(
                    collection_name=collection_name,
                    scroll_filter=scroll_filter,
                    limit=len(point_ids),
                    **kwargs,
                )
                scrolled: list[Any] = response_scroll
                return scrolled

            response = await self.client.retrieve(
                collection_name=collection_name,
                ids=point_ids,
                **kwargs,
            )
            retrieved: list[Any] = response
            return retrieved
        except Exception as e:
            logger.error(f"Retrieve from '{collection_name}' failed: {e}")
            raise VectorStoreError(f"Retrieve failed: {e}") from e

    @get_circuit_breaker("vectorstore")
    @retry(max_attempts=3, exponential_base=2.0)
    async def delete(
        self, collection_name: str, point_ids: list[int | str], **kwargs: Any
    ) -> None:
        """
        Delete points from Qdrant collection.

        Args:
            collection_name: Name of the collection
            point_ids: List of point IDs to delete
            **kwargs: Additional parameters (wait, etc.)
        """
        try:
            wait = kwargs.get("wait", True)

            # See retrieve(): list is invariant, so widen the element type.
            ids: list[int | str | UUID] = list(point_ids)
            await self.client.delete(
                collection_name=collection_name,
                points_selector=ids,
                wait=wait,
            )
            logger.debug(f"Deleted {len(point_ids)} points from '{collection_name}'")
        except Exception as e:
            logger.error(f"Failed to delete points from '{collection_name}': {e}")
            raise VectorStoreError(f"Delete failed: {e}") from e

    async def list_collections(self) -> list[str]:
        """Names of every collection on the server."""
        return [c.name for c in (await self.client.get_collections()).collections]

    async def collection_exists(self, collection_name: str) -> bool:
        """Check if collection exists; raise VectorStoreError if unreachable."""
        try:
            collections = await self.client.get_collections()
        except Exception as e:  # unreachable != missing: never answer False
            raise VectorStoreError(f"Collection check failed: {e}") from e
        return any(c.name == collection_name for c in collections.collections)

    @get_circuit_breaker("vectorstore")
    @retry(max_attempts=3, exponential_base=2.0)
    async def scroll(
        self,
        collection_name: str,
        limit: int = 100,
        offset: int | str | None = None,
        **kwargs: Any,
    ) -> Any:
        """
        Scroll through collection points.

        Args:
            collection_name: Name of the collection
            limit: Number of points to return
            offset: Offset for pagination
            **kwargs: Additional parameters

        Returns:
            Scroll response with points and next offset
        """
        try:
            tenant_id = kwargs.pop("tenant_id", None)
            scroll_filter = kwargs.pop("scroll_filter", kwargs.pop("filter", None))

            if tenant_id:
                scroll_filter = scope_filter_to_tenant(scroll_filter, tenant_id)

            if scroll_filter:
                kwargs["scroll_filter"] = scroll_filter

            return await self.client.scroll(
                collection_name=collection_name, limit=limit, offset=offset, **kwargs
            )
        except Exception as e:
            logger.error(f"Scroll in '{collection_name}' failed: {e}")
            raise VectorStoreError(f"Scroll failed: {e}") from e

    async def delete_by_filter(
        self, collection_name: str, key: str, value: Any, **kwargs: Any
    ) -> None:
        """
        Delete points by filtering on a payload field.

        Body in ``_qdrant_queries.delete_by_filter_impl`` (module size cap).

        Args:
            collection_name: Name of the collection
            key: Payload field key (e.g., "document_id")
            value: Value to match. A ``list``/``tuple``/``set`` means
                "match ANY of these values" — one round-trip for a whole
                batch instead of one delete call per value.
            **kwargs: Additional parameters (wait, etc.)
        """
        from baselith.core.services.vectorstore.providers._qdrant_queries import (
            delete_by_filter_impl,
        )

        await delete_by_filter_impl(self, collection_name, key, value, **kwargs)
