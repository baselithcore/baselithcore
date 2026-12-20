"""DSR provider for long-term chat memory: the ``agent_memory`` collection.

With ``CHAT_LONG_TERM_MEMORY_ENABLED`` the orchestrator writes one item per
exchange -- the user's question and the answer, verbatim -- into the vector
store, stamped with the owner the caller resolved to (``memory_scope``). That is
a per-person log of what they asked, and a subject-access export or an erasure
that did not reach it would report a complete result while leaving it behind.

**What identifies the subject.** An authenticated caller's items carry
``memory_scope == "user:<id>"``; the provider matches the DSR ``subject_id``
against exactly that string. An anonymous caller's items carry
``conversation:<id>``, an id the *client* chose: nothing ties it to a person, so
those items are not reachable by a subject request (a tenant purge removes
them), the same class as a run that recorded no user.

**Why the filter is typed.** The Qdrant provider's ``scroll`` merges the tenant
condition into a ``Filter`` it is given and *replaces anything else with the
tenant condition alone*: a dict filter is silently dropped there, which would
turn a per-subject export into a whole-tenant disclosure (the pgvector provider
does accept a dict). :func:`scope_filter` therefore builds a typed filter
whenever ``qdrant_client`` imports, and every point read back is checked against
the scope and tenant again before it is exported or counted, so a backend that
ignores the filter cannot widen the answer.

Every read and the delete are bound to the active tenant
(:func:`~baselith.core.context.get_current_tenant_id`, the tenant the vector
service itself applies), so one tenant's admin never reaches another's items.

Not implemented on purpose: retention (the sweep is cross-tenant and the vector
service's scroll is not), rectification and restriction (the vector service has
no payload update). The service reports a provider lacking an optional right as
unsupported rather than hiding it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from baselith.core.context import get_current_tenant_id
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "AGENT_MEMORY_COLLECTION",
    "MAX_EXPORTED_MEMORIES",
    "SCOPE_KEY",
    "AgentMemoryDataProvider",
    "scope_filter",
    "user_scope",
]

#: The payload key naming the owner of a memory. Spelled out rather than imported
#: from :mod:`baselith.core.memory.mixins.search` (``SCOPE_METADATA_KEY``): any
#: submodule of ``baselith.core.memory`` loads the whole package, ~110 modules a
#: privacy-enabled start would pay for. A test pins the two together.
SCOPE_KEY = "memory_scope"

#: The collection chat memory (and the process-wide memory) persists into.
AGENT_MEMORY_COLLECTION = "agent_memory"

#: Stored items an export names before it stops and says so.
MAX_EXPORTED_MEMORIES = 1000

#: Points read per page.
_PAGE_SIZE = 200

#: Payload keys an export record carries as fields of their own (or never).
_RECORD_KEYS = frozenset({"type", "kind", "created_at", "score"})


def user_scope(subject_id: str) -> str:
    """The ``memory_scope`` the orchestrator stamps on a user's memories.

    Raises:
        ValueError: ``subject_id`` is empty, which would name the scope
            ``"user:"`` and match nobody on purpose.
    """
    if not subject_id:
        raise ValueError("a memory export or erasure needs a subject id")
    return f"user:{subject_id}"


def scope_filter(scope: str) -> Any:
    """A scroll filter for one ``memory_scope``, typed whenever it can be.

    A typed ``Filter`` works on both vector backends. A plain dict is only safe
    on pgvector and is used only when ``qdrant_client`` is not installed, in
    which case Qdrant cannot be the backend. Build a new one per page: the
    Qdrant provider appends the tenant condition to the filter it is handed.
    """
    try:
        from qdrant_client.models import FieldCondition, Filter, MatchValue
    except ImportError:
        return {SCOPE_KEY: scope}
    return Filter(must=[FieldCondition(key=SCOPE_KEY, match=MatchValue(value=scope))])


def _is_absent(exc: BaseException | None) -> bool:
    """Whether ``exc`` (or an exception it was raised from) says the collection is absent."""
    while exc is not None:
        text = str(exc).lower()
        if (
            getattr(exc, "status_code", None) == 404
            or "doesn't exist" in text
            or "not found: collection" in text
            or ("relation" in text and "does not exist" in text)
        ):
            return True
        exc = exc.__cause__
    return False


def _record(point: Any, owned: frozenset[str]) -> dict[str, Any]:
    """One stored point as an export record (no vector, no internal keys)."""
    payload = dict(getattr(point, "payload", None) or {})
    return {
        "id": str(point.id),
        "document_id": payload.get("document_id"),
        "chunk_index": payload.get("chunk_index"),
        "chunk_count": payload.get("chunk_count"),
        "type": payload.get("type"),
        "kind": payload.get("kind"),
        "content": payload.get("text", ""),
        "created_at": payload.get("created_at"),
        "metadata": {k: v for k, v in payload.items() if k not in owned},
    }


class AgentMemoryDataProvider:
    """DSR provider over the long-term memory collection.

    Satisfies :class:`~baselith.core.privacy.provider.DataProvider`. The opaque
    ``subject_id`` is matched against ``memory_scope == "user:<subject_id>"``.
    A long exchange is stored as several points (chunks); export and erasure
    count points, and each export record names its ``document_id`` and chunk.

    Args:
        vector_service: The vector service to read and delete through. Defaults
            to the process-wide one, resolved on first use so registering the
            provider at startup builds no client.
        collection: The collection holding the memories.
    """

    name = "agent_memory"

    def __init__(
        self,
        vector_service: Any | None = None,
        collection: str = AGENT_MEMORY_COLLECTION,
    ) -> None:
        self._vector_service = vector_service
        self._collection = collection

    def _service(self) -> Any:
        if self._vector_service is None:
            from baselith.core.services.vectorstore.service import (
                get_vectorstore_service,
            )

            self._vector_service = get_vectorstore_service()
        return self._vector_service

    async def _collection_present(self, service: Any) -> bool:
        """Whether the collection exists; unreachable raises, it is not "absent".

        Asked first where the backend can answer, so a deployment that never
        wrote a memory does not spend three retries and a circuit-breaker
        failure on a permanent 404.
        """
        exists = getattr(getattr(service, "provider", None), "collection_exists", None)
        if not callable(exists):
            return True
        return bool(await exists(self._collection))

    async def _matching(
        self, service: Any, scope: str, tenant: str, *, payload: bool | list[str]
    ) -> AsyncIterator[Any]:
        """Yield the points of ``scope`` in ``tenant``, page by page.

        The filter narrows the read; the payload check below is what the answer
        rests on, so a backend that drops or misreads the filter yields nothing
        it should not.
        """
        offset: Any = None
        while True:
            page = await service.scroll(
                collection_name=self._collection,
                limit=_PAGE_SIZE,
                offset=offset,
                scroll_filter=scope_filter(scope),
                with_payload=payload,
                with_vectors=False,
            )
            points, next_offset = page if isinstance(page, tuple) else (page, None)
            for point in points or []:
                stored = getattr(point, "payload", None) or {}
                if stored.get(SCOPE_KEY) == scope and stored.get("tenant_id") == tenant:
                    yield point
            if next_offset is None or not points:
                return
            if next_offset == offset:
                raise RuntimeError("vector store scroll did not advance its offset")
            offset = next_offset

    async def export(self, subject_id: str) -> dict[str, Any]:
        """The subject's stored memories (right to access, Art. 15/20).

        Returns:
            ``{"memories": [...], "truncated": bool}``: each record carries the
            point ``id``, ``document_id``, ``chunk_index``/``chunk_count``,
            ``type``, ``kind``, ``content``, ``created_at`` and the remaining
            ``metadata``. At most :data:`MAX_EXPORTED_MEMORIES` records, with
            ``truncated`` true beyond that. An absent collection is an empty
            export.

        Raises:
            ValueError: ``subject_id`` is empty.
            Exception: The store could not be read; the service records the
                provider as failed rather than as empty.
        """
        scope = user_scope(subject_id)
        tenant = get_current_tenant_id()
        service = self._service()
        from baselith.core.services.vectorstore._indexing import RESERVED_PAYLOAD_KEYS

        owned = RESERVED_PAYLOAD_KEYS | _RECORD_KEYS
        records: list[dict[str, Any]] = []
        try:
            if not await self._collection_present(service):
                return {"memories": [], "truncated": False}
            async for point in self._matching(service, scope, tenant, payload=True):
                records.append(_record(point, owned))
                if len(records) > MAX_EXPORTED_MEMORIES:
                    break
        except Exception as exc:
            if _is_absent(exc):
                return {"memories": [], "truncated": False}
            raise
        return {
            "memories": records[:MAX_EXPORTED_MEMORIES],
            "truncated": len(records) > MAX_EXPORTED_MEMORIES,
        }

    async def erase(self, subject_id: str) -> int:
        """Delete the subject's stored memories (right to erasure, Art. 17).

        Counts the points first, deletes by exact ``memory_scope`` and tenant,
        then invalidates the search cache so a deleted memory is not recalled
        from it.

        Returns:
            Points removed. ``0`` is a true zero: nothing stored for the
            subject, or no collection yet.

        Raises:
            ValueError: ``subject_id`` is empty.
            NotImplementedError: The backend cannot delete by filter.
            Exception: The store could not be read or written; the service
                records the provider as failed, never as ``0`` removed.
        """
        scope = user_scope(subject_id)
        tenant = get_current_tenant_id()
        service = self._service()
        delete_by_filter = getattr(
            getattr(service, "provider", None), "delete_by_filter", None
        )
        if delete_by_filter is None:
            raise NotImplementedError(
                "the vector store cannot delete by filter, so a subject's "
                "memories cannot be erased"
            )
        try:
            if not await self._collection_present(service):
                return 0
            found = 0
            async for _ in self._matching(
                service, scope, tenant, payload=[SCOPE_KEY, "tenant_id"]
            ):
                found += 1
        except Exception as exc:
            if _is_absent(exc):
                return 0
            raise
        if not found:
            return 0
        await delete_by_filter(
            collection_name=self._collection,
            key=SCOPE_KEY,
            value=scope,
            tenant_id=tenant,
        )
        await service.invalidate_search_cache(self._collection)
        logger.info(
            "agent_memory_erased",
            extra={
                "collection": self._collection,
                "tenant_id": tenant,
                "points": found,
            },
        )
        return found
