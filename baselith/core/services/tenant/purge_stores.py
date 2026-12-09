"""Tenant erasure outside the relational tables — vectors and shared caches.

:func:`baselith.core.services.tenant.purge.purge_tenant_data` deletes rows from every
table carrying a ``tenant_id`` column. Two stores hold tenant data without one:

* **Vector store** — every indexed chunk carries ``tenant_id`` in its payload
  (a pgvector ``vs_*`` table's JSONB column, or a Qdrant point payload). They
  are removed with the provider's ``delete_by_filter(key="tenant_id")`` across
  every collection the provider lists.
* **Redis caches** — every tenant-scoped cache writes under
  ``{CACHE_REDIS_PREFIX}:{tenant}:…`` (chat response/pre-check/rerank/history
  caches, the vector search cache, the embedding/learner caches built on
  ``baselith.core.optimization.caching.RedisCache``). The whole keyspace is dropped.

In-process caches (the ``local`` cache backend, the semantic LLM cache) live
in each worker's memory; no single process can reach the others, so they are
left to expire on their TTLs.

:func:`unreachable_stores` names, for the deployment as configured, every store
that holds tenant data and that neither function reads, so a purge result can
say what it did *not* erase instead of implying the tables were everything.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from baselith.core.db.connection import system_tenant_scope
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = ["TenantStoresPurge", "purge_tenant_stores", "unreachable_stores"]

_SCAN_BATCH = 500
_GLOB_SPECIAL = str.maketrans({c: f"\\{c}" for c in "*?[]\\"})


@dataclass
class TenantStoresPurge:
    """Outcome of :func:`purge_tenant_stores`.

    Attributes:
        vector_collections: Collections the tenant's points were deleted from.
        cache_keys_deleted: Redis keys removed from the tenant's keyspace.
        errors: ``{store: message}`` for every store that could not be purged.
            A ``vectorstore`` entry means tenant vectors may remain.
    """

    vector_collections: list[str] = field(default_factory=list)
    cache_keys_deleted: int = 0
    errors: dict[str, str] = field(default_factory=dict)


async def _collections(service: Any) -> list[str]:
    """Collections to purge: every one the provider lists.

    A provider that can list and lists none has nothing to erase — falling
    back to the configured default there would try a collection that does not
    exist and block the erasure on a fresh deployment. Only a provider with no
    ``list_collections`` falls back to the configured default.
    """
    lister = getattr(service.provider, "list_collections", None)
    if lister is None:
        return [service.config.collection_name]
    return list(await lister())


async def _purge_vectors(tenant_id: str, outcome: TenantStoresPurge) -> None:
    try:
        from baselith.core.services.vectorstore.service import get_vectorstore_service

        service = get_vectorstore_service()
        delete = getattr(service.provider, "delete_by_filter", None)
        if delete is None:
            outcome.errors["vectorstore"] = "provider lacks delete_by_filter"
            return
        with system_tenant_scope():
            for name in await _collections(service):
                await delete(collection_name=name, key="tenant_id", value=tenant_id)
                outcome.vector_collections.append(name)
    except Exception as exc:
        outcome.errors["vectorstore"] = str(exc)
        logger.error("Tenant %s vector purge failed: %s", tenant_id, exc)


async def _purge_redis(tenant_id: str, outcome: TenantStoresPurge) -> None:
    client = None
    try:
        from baselith.core.cache.redis_cache import create_redis_client
        from baselith.core.config import get_storage_config

        cfg = get_storage_config()
        client = create_redis_client(cfg.cache_redis_url)
        prefix = cfg.cache_redis_prefix.rstrip(":")
        pattern = f"{prefix}:{tenant_id.translate(_GLOB_SPECIAL)}:*"
        batch: list[Any] = []
        async for key in client.scan_iter(match=pattern, count=_SCAN_BATCH):
            batch.append(key)
            if len(batch) >= _SCAN_BATCH:
                outcome.cache_keys_deleted += int(await client.delete(*batch))
                batch.clear()
        if batch:
            outcome.cache_keys_deleted += int(await client.delete(*batch))
    except Exception as exc:
        outcome.errors["redis_cache"] = str(exc)
        logger.warning("Tenant %s cache purge failed: %s", tenant_id, exc)
    finally:
        if client is not None:
            try:
                await client.aclose()
            except Exception:  # silent-ok: closing a pool must not fail erasure
                pass


async def purge_tenant_stores(tenant_id: str) -> TenantStoresPurge:
    """Delete a tenant's vector points and shared (Redis) cache entries.

    Idempotent. Failures are collected per store rather than raised, so one
    unreachable store never hides what the other did; the caller decides
    whether a failure blocks the erasure (``purge_tenant_data`` does, for the
    vector store).

    Args:
        tenant_id: The tenant being erased.

    Returns:
        What was purged, and the per-store errors.
    """
    outcome = TenantStoresPurge()
    await _purge_vectors(tenant_id, outcome)
    await _purge_redis(tenant_id, outcome)
    return outcome


def unreachable_stores() -> dict[str, str]:
    """Stores this deployment uses that a tenant purge does not read, and why.

    Read from configuration only (nothing is opened or queried), so it is safe
    to call before, during or after a purge. A store appears only when the
    deployment actually runs it.

    Returns:
        ``{store: reason}``; an empty map means the purge reached everything
        this module knows about. Never contains a path or a credential.
    """
    from baselith.core.config import get_storage_config
    from baselith.core.config.audit import get_audit_config
    from baselith.core.config.privacy import get_privacy_config
    from baselith.core.orchestration.checkpoint_factory import (
        resolved_checkpoint_backend,
    )

    missed: dict[str, str] = {}
    backend = resolved_checkpoint_backend()
    if backend == "sqlite":
        missed["checkpoints_sqlite"] = (
            "run state in the SQLite file named by "
            "ORCHESTRATOR_CHECKPOINT_SQLITE_PATH is not read; remove it, or "
            "erase runs per data subject"
        )
    elif backend == "memory":
        missed["checkpoints_memory"] = (
            "run state in each worker's memory is not reachable from here; it is "
            "gone at the next restart"
        )
    if get_privacy_config().enabled:
        missed["consent_log"] = (
            "the consent log is keyed by data subject, not swept by tenant; "
            "erase it through the privacy API"
        )
        missed["dsr_requests"] = (
            "the data-subject request register is kept as accountability "
            "evidence (GDPR Art. 12(3)) and is not tenant-purged"
        )
    audit = get_audit_config()
    if audit.enabled and audit.db_path:
        missed["audit_trail"] = (
            "the audit trail is append-only by design; its records leave through "
            "AUDIT_RETENTION_DAYS, not a tenant purge"
        )
    if str(get_storage_config().cache_backend).lower() == "local":
        missed["local_caches"] = (
            "in-process caches (including chat history) live in each worker's "
            "memory and expire on their TTL"
        )
    return missed
