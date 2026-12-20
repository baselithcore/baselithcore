"""Vector backends for the memory DSR tests: the real providers, a fake engine.

Both backends run the **real provider code** (``QdrantProvider.scroll`` and
``delete_by_filter``, ``PgVectorProvider.scroll`` and ``delete_by_filter``, the
real ``VectorStoreService`` on top) and replace only the engine underneath:

* Qdrant: a client whose ``scroll`` / ``delete`` evaluate the ``Filter`` they
  are handed. The real provider merges the tenant condition into a ``Filter``
  and *replaces anything else with the tenant condition alone*, so a dict filter
  really is dropped here, as it is in production.
* pgvector: a cursor that interprets the handful of SQL shapes the provider
  emits and refuses any it does not know, so a change in the generated SQL fails
  the test instead of being passed over.
"""

from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from baselith.core.services.vectorstore.service import VectorStoreService

COLLECTION = "agent_memory"


def payload_of(
    tenant: str, scope: str | None, text: str, **extra: Any
) -> dict[str, Any]:
    """A point payload shaped like the one ``VectorMemoryProvider`` writes."""
    payload: dict[str, Any] = {
        "text": text,
        "source": text,
        "document_id": f"doc-{text}",
        "tenant_id": tenant,
        "chunk_index": 0,
        "chunk_count": 1,
        "type": "episodic",
        "kind": "exchange",
        "intent": "qa",
        "created_at": "2026-12-01T10:00:00+00:00",
        "score": 1.0,
        **extra,
    }
    if scope is not None:
        payload["memory_scope"] = scope
    return payload


class _Cache:
    """Stands in for the Redis-backed search and embedding caches."""

    async def get(self, key: str) -> Any:
        return None

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        return None


def build_service(provider: Any) -> VectorStoreService:
    """The real service over ``provider``, with its caches faked."""
    config = SimpleNamespace(
        collection_name=COLLECTION,
        search_limit=10,
        search_cache_enabled=True,
        search_cache_ttl=300,
        embedding_model="m",
        embedding_dim=2,
        embedding_cache_ttl=60,
        provider="test",
    )
    service = VectorStoreService(config=config, provider=provider)
    service.search_cache = _Cache()
    service.orchestrator.search_cache = service.search_cache
    service.cache = _Cache()
    return service


def _record_matches(payload: dict[str, Any], flt: Any) -> bool:
    """Evaluate a qdrant ``Filter`` (``must`` of ``FieldCondition``) on a payload."""
    for cond in flt.must or []:
        match = cond.match
        value = payload.get(cond.key)
        if hasattr(match, "any") and match.any is not None:
            if value not in match.any:
                return False
        elif value != match.value:
            return False
    return True


class FakeQdrantClient:
    """The slice of ``AsyncQdrantClient`` the provider calls, over a dict."""

    def __init__(self, *_: Any, **__: Any) -> None:
        self.points: dict[str, dict[str, Any]] = {}
        self.collections: set[str] = {COLLECTION}
        self.scroll_filters: list[Any] = []
        self.delete_selectors: list[Any] = []
        self.unreachable = False

    async def get_collections(self) -> Any:
        if self.unreachable:
            raise ConnectionError("qdrant down")
        return SimpleNamespace(
            collections=[SimpleNamespace(name=n) for n in self.collections]
        )

    async def scroll(
        self,
        collection_name: str,
        limit: int,
        offset: Any = None,
        scroll_filter: Any = None,
        with_payload: Any = True,
        **_: Any,
    ) -> tuple[list[Any], Any]:
        self.scroll_filters.append(scroll_filter)
        ids = sorted(self.points)
        if offset is not None:
            ids = [i for i in ids if i >= offset]
        hits = [
            i
            for i in ids
            if scroll_filter is None or _record_matches(self.points[i], scroll_filter)
        ]
        page, rest = hits[:limit], hits[limit:]
        records = []
        for pid in page:
            payload = self.points[pid]
            if isinstance(with_payload, list):
                payload = {k: v for k, v in payload.items() if k in with_payload}
            records.append(SimpleNamespace(id=pid, payload=dict(payload)))
        return records, (rest[0] if rest else None)

    async def delete(
        self, collection_name: str, points_selector: Any, **_: Any
    ) -> None:
        self.delete_selectors.append(points_selector)
        for pid in [
            i for i, p in self.points.items() if _record_matches(p, points_selector)
        ]:
            del self.points[pid]


class FakePgCursor:
    """Interprets the SQL ``PgVectorProvider`` emits for scroll and delete."""

    def __init__(self, tables: dict[str, dict[str, dict[str, Any]]]) -> None:
        self.tables = tables
        self.statements: list[tuple[str, list[Any]]] = []
        self.rowcount = 0
        self._rows: list[dict[str, Any]] = []

    def _predicate(self, fragment: str, params: list[Any]) -> Any:
        if fragment == "id > %s":
            bound = params.pop(0)
            return lambda pid, p: pid > bound
        if fragment == "payload @> %s::jsonb":
            want = json.loads(params.pop(0))
            return lambda pid, p: all(p.get(k) == v for k, v in want.items())
        if fragment == "payload->>%s = %s":
            key, value = params.pop(0), params.pop(0)
            return lambda pid, p: str(p.get(key)) == value
        if fragment == "payload->>%s = ANY(%s)":
            key, values = params.pop(0), params.pop(0)
            return lambda pid, p: str(p.get(key)) in values
        raise AssertionError(f"fake pgvector cannot interpret {fragment!r}")

    async def execute(self, sql: str, params: Any = None) -> None:
        values = list(params or [])
        self.statements.append((sql, list(values)))
        found = re.search(r"(?:FROM|DELETE FROM) (vs_\w+)", sql)
        assert found, sql
        table = found.group(1)
        if table not in self.tables:
            raise RuntimeError(f'relation "{table}" does not exist')
        where = re.search(r"WHERE (.*?)(?: ORDER BY|$)", sql)
        predicates = [
            self._predicate(f.strip(), values)
            for f in (where.group(1).split(" AND ") if where else [])
        ]
        rows = sorted(self.tables[table].items())
        hits = [(i, p) for i, p in rows if all(pred(i, p) for pred in predicates)]
        if sql.startswith("DELETE"):
            for pid, _ in hits:
                del self.tables[table][pid]
            self.rowcount = len(hits)
            return
        limit = int(values.pop(0))
        self._rows = [{"id": i, "payload": p} for i, p in hits[:limit]]

    async def fetchall(self) -> list[dict[str, Any]]:
        return self._rows


class Backend:
    """One vector backend under a real service, seeded and inspected uniformly."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self._seq = 0
        self._patches: list[Any] = []
        if kind == "qdrant":
            patcher = patch(
                "baselith.core.services.vectorstore.providers.qdrant_provider."
                "AsyncQdrantClient",
                FakeQdrantClient,
            )
            patcher.start()
            self._patches.append(patcher)
            from baselith.core.services.vectorstore.providers.qdrant_provider import (
                QdrantProvider,
            )

            self.provider: Any = QdrantProvider()
            self.client: FakeQdrantClient = self.provider.client
            self.cursor = None
        else:
            from baselith.core.services.vectorstore.providers.pgvector_provider import (
                PgVectorProvider,
            )

            self.tables: dict[str, dict[str, dict[str, Any]]] = {f"vs_{COLLECTION}": {}}
            self.cursor = FakePgCursor(self.tables)
            cursor = self.cursor

            @asynccontextmanager
            async def _cursor(*_: Any, **__: Any) -> Any:
                yield cursor

            patcher = patch(
                "baselith.core.services.vectorstore.providers.pgvector_provider."
                "get_async_cursor",
                _cursor,
            )
            patcher.start()
            self._patches.append(patcher)
            self.provider = PgVectorProvider()
        self.service = build_service(self.provider)

    def close(self) -> None:
        for patcher in self._patches:
            patcher.stop()

    def _store(self) -> dict[str, dict[str, Any]]:
        if self.kind == "qdrant":
            return self.client.points
        return self.tables[f"vs_{COLLECTION}"]

    def add(self, tenant: str, scope: str | None, text: str, **extra: Any) -> None:
        self._seq += 1
        self._store()[f"{self._seq:06d}"] = payload_of(tenant, scope, text, **extra)

    def texts(self, tenant: str | None = None) -> set[str]:
        """Texts still stored, optionally for one tenant only."""
        return {
            p["text"]
            for p in self._store().values()
            if tenant is None or p["tenant_id"] == tenant
        }

    def drop_collection(self) -> None:
        if self.kind == "qdrant":
            self.client.collections.clear()
        else:
            self.tables.clear()
