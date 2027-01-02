"""
Document Indexing State management logic.

Handles persistent indexing state using Redis, fingerprinting-based change detection,
and indexing statistics tracking.
"""

import json
from dataclasses import dataclass, field
from typing import Any, NamedTuple
from urllib.parse import quote

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)


@dataclass
class IndexingStats:
    """Statistics from an indexing run."""

    new_documents: int = 0
    skipped_documents: int = 0
    deleted_documents: int = 0
    #: Documents the store did not accept; the next run tries them again.
    failed_documents: int = 0
    #: Documents no source listed that were left in the index all the same,
    #: because the source they came from was not read to the end.
    kept_documents: int = 0
    graph_writes: int = 0
    duration_seconds: float = 0.0
    per_origin: dict[str, int] = field(default_factory=dict)
    #: Source name -> why its listing could not be trusted in this run.
    incomplete_sources: dict[str, str] = field(default_factory=dict)

    def problem(self) -> str | None:
        """One line for an operator when the run was not a full success.

        An unused source (no folder, nothing ever indexed from it) is not a
        problem, so a fresh install without documents does not report one.
        """
        parts = []
        touched = self.new_documents or self.skipped_documents or self.kept_documents
        if self.incomplete_sources and touched:
            reasons = "; ".join(
                f"{name}: {why}" for name, why in self.incomplete_sources.items()
            )
            parts.append(
                f"partial run, {self.kept_documents} unlisted documents kept ({reasons})"
            )
        if self.failed_documents:
            parts.append(f"{self.failed_documents} documents could not be written")
        return "; ".join(parts) or None


@dataclass
class IndexedDocument:
    """Tracked state of an indexed document.

    An empty ``fingerprint`` marks a document found in the store with no record
    of how it was written: it is due for a rewrite, or for removal.
    """

    fingerprint: str
    metadata: dict[str, Any] = field(default_factory=dict)
    mtime: float | None = None
    size: int | None = None
    #: Name of the source that listed it: only that source can remove it.
    source: str = ""
    #: Embedding and chunking settings it was written with.
    signature: str = ""


class IndexScope(NamedTuple):
    """What one registry describes: a tenant's documents in one collection."""

    tenant: str
    provider: str
    collection: str


#: The single registry of earlier releases. It named neither tenant nor
#: collection nor settings, so nothing in it can be relied on.
_LEGACY_STATE_KEY = "baselith:indexing:state"


class IndexStateStore:
    """
    Manages persistence and retrieval of indexing state.
    """

    def __init__(self) -> None:
        self._redis: Any | None = None

    @staticmethod
    def _key(scope: IndexScope) -> str:
        """Redis key of a registry.

        It sits in the tenant's own keyspace, so erasing a tenant drops it with
        the tenant's caches: it holds document titles.
        """
        from baselith.core.config import get_storage_config

        prefix = str(get_storage_config().cache_redis_prefix).rstrip(":")
        collection = quote(scope.collection, safe="")
        return (
            f"{prefix}:{scope.tenant}:indexing-state:v2:{scope.provider}:{collection}"
        )

    def _get_redis_client(self) -> Any:
        """Initialize and retrieve the Redis client."""
        if self._redis:
            return self._redis

        try:
            from baselith.core.cache import create_redis_client
            from baselith.core.config import get_storage_config

            config = get_storage_config()
            if not config.cache_redis_url:
                logger.warning(
                    "[indexing] No Redis URL configured for state persistence"
                )
                return None

            self._redis = create_redis_client(config.cache_redis_url)
            return self._redis
        except Exception as e:
            logger.error(f"[indexing] Failed to initialize Redis client: {e}")
            return None

    async def load_state(self, scope: IndexScope) -> dict[str, IndexedDocument] | None:
        """Read the registry of ``scope``.

        Returns:
            The registry, or ``None`` when there is none to read: never written,
            no Redis, or Redis unreachable. ``None`` is not "nothing is
            indexed"; the caller has to look at the store to know that.
        """
        redis = self._get_redis_client()
        if redis is None:
            return None

        try:
            data = await redis.get(self._key(scope))
            if not data:
                # Dropped, not adopted: after a rollback the earlier release
                # would trust it and skip documents whose points are gone.
                await redis.delete(_LEGACY_STATE_KEY)
                return None
            indexed_items = {
                uid: IndexedDocument(
                    fingerprint=doc["fingerprint"],
                    metadata=doc.get("metadata", {}),
                    source=doc.get("source", ""),
                    signature=doc.get("signature", ""),
                )
                for uid, doc in json.loads(data).items()
            }
        except Exception as e:
            logger.warning(f"[indexing] Failed to load state from Redis: {e}")
            return None
        logger.info(
            "[indexing] Loaded %d document states from Redis", len(indexed_items)
        )
        return indexed_items

    async def save_state(
        self, scope: IndexScope, indexed_items: dict[str, IndexedDocument]
    ) -> None:
        """Persist the registry of ``scope``."""
        redis = self._get_redis_client()
        if redis is None:
            return

        try:
            state = {
                uid: {
                    "fingerprint": doc.fingerprint,
                    "metadata": doc.metadata,
                    "source": doc.source,
                    "signature": doc.signature,
                }
                for uid, doc in indexed_items.items()
            }
            await redis.set(self._key(scope), json.dumps(state))
            logger.debug(
                "[indexing] Saved %d document states to Redis", len(indexed_items)
            )
        except Exception as e:
            logger.warning(f"[indexing] Failed to save state to Redis: {e}")

    async def close(self) -> None:
        """Close Redis resources."""
        if self._redis:
            try:
                await self._redis.close()
            except Exception as e:
                logger.warning(f"Error closing Redis client: {e}")
            finally:
                self._redis = None
