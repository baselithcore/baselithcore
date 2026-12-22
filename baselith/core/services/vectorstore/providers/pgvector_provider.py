"""PostgreSQL + pgvector vector store provider.

Second concrete backend for :class:`~baselith.core.services.vectorstore.interfaces.VectorStoreProtocol`
— for stacks that already run Postgres and don't want a dedicated vector
database. One table per collection (``vs_<name>``) with an HNSW cosine index;
search scores are cosine similarity (``1 - (embedding <=> query)``), matching
Qdrant's default metric so providers are interchangeable.

Results are lightweight :class:`PgVectorPoint` objects duck-compatible with
Qdrant hits: consumers already read ``hit.id`` / ``hit.score`` /
``getattr(hit, "payload", {})``.

Requires the ``vector`` extension in the target database
(``CREATE EXTENSION IF NOT EXISTS vector`` is attempted at collection
creation; it needs sufficient privileges once per database). No new Python
dependency — vectors cross the wire in pgvector's text encoding.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from psycopg.rows import dict_row

from baselith.core.config.vectorstore import get_vectorstore_config
from baselith.core.db.connection import get_async_cursor
from baselith.core.observability.logging import get_logger
from baselith.core.services.vectorstore._dimension import (
    EmbeddingDimensionMismatchError,
)
from baselith.core.services.vectorstore.exceptions import VectorStoreError
from baselith.core.services.vectorstore.providers._pgvector_encoding import (
    _encode_vector,
)
from baselith.core.services.vectorstore.providers._pgvector_lexical import (
    PgVectorLexicalMixin,
)
from baselith.core.services.vectorstore.providers._pgvector_match import (
    match_fragment,
)
from baselith.core.services.vectorstore.providers._pgvector_search import (
    EXTVERSION_SQL,
    bind_vector_once,
    fetch_in_transaction,
    version_tuple,
)
from baselith.core.utils import jsoncodec

logger = get_logger(__name__)

_NAME_RE = re.compile(r"^[a-zA-Z0-9_]+$")

#: Name of the vector column every collection table uses.
_VECTOR_COLUMN = "embedding"

#: Declared width of an existing ``vector`` column. pgvector stores the
#: dimension directly in ``atttypmod``; an unconstrained ``vector`` column
#: reports ``-1``, which is "unknown", not "zero".
_DIMENSION_SQL = (
    "SELECT a.atttypmod FROM pg_attribute a "
    "JOIN pg_class c ON c.oid = a.attrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE c.relname = %s AND a.attname = %s "
    "AND a.attnum > 0 AND NOT a.attisdropped "
    "AND n.nspname = ANY(current_schemas(false))"
)


def _table(collection_name: str) -> str:
    """Sanitized physical table name for a collection (defense in depth).

    The returned identifier is the ONLY dynamic fragment ever interpolated
    into this module's SQL (all values go through bind parameters). It is
    strictly ``vs_`` + ``[a-zA-Z0-9_]+`` — no quotes, spaces, or separators
    can pass — so the ``B608`` findings on those f-strings are false
    positives, suppressed at each site with ``# nosec B608``.
    """
    if not _NAME_RE.match(collection_name or ""):
        raise VectorStoreError(
            f"Invalid collection name {collection_name!r}: only [a-zA-Z0-9_] allowed."
        )
    return f"vs_{collection_name.lower()}"


@dataclass(frozen=True)
class PgVectorPoint:
    """A stored/retrieved point, duck-compatible with Qdrant hit objects."""

    id: str
    payload: dict[str, Any] = field(default_factory=dict)
    score: float | None = None
    vector: list[float] | None = None


def _row_payload(row: dict[str, Any]) -> dict[str, Any]:
    payload = row.get("payload") or {}
    if isinstance(payload, str):
        payload = jsoncodec.loads(payload)
    return payload


def _condition_sql(condition: Any, params: list[Any], negate: bool) -> str:
    """Translate one qdrant-style FieldCondition to a payload predicate.

    Duck-typed on ``.key`` + ``.match`` (with ``.value`` or ``.any``) so no
    qdrant-client import is needed — callers like the chat retrieval mixins
    keep passing real ``qdrant_client.models`` objects unchanged.
    """
    key = getattr(condition, "key", None)
    match = getattr(condition, "match", None)
    if key is None or match is None:
        raise VectorStoreError(
            f"Unsupported filter condition for pgvector: {condition!r} "
            "(expected a FieldCondition-like object with .key and .match)."
        )
    any_values = getattr(match, "any", None)
    fragment = match_fragment(
        str(key),
        list(any_values) if any_values is not None else getattr(match, "value", None),
        params,
        negate=negate,
    )
    return f"NOT ({fragment})" if negate else fragment


def _filter_where(
    filter_obj: Any, tenant_id: str | None, params: list[Any]
) -> list[str]:
    """WHERE fragments for a tenant + a dict or qdrant-style filter.

    Mirrors the Qdrant provider's semantics: the tenant condition is always
    ANDed in when a ``tenant_id`` is given, on top of whatever filter the
    caller supplied.
    """
    where: list[str] = []
    if tenant_id:
        where.append("payload @> %s::jsonb")
        params.append(jsoncodec.dumps({"tenant_id": tenant_id}).decode())
    if filter_obj is None:
        return where
    if isinstance(filter_obj, dict):
        if filter_obj:
            where.append("payload @> %s::jsonb")
            params.append(jsoncodec.dumps(filter_obj).decode())
        return where
    must = getattr(filter_obj, "must", None)
    must_not = getattr(filter_obj, "must_not", None)
    if must is None and must_not is None:
        raise VectorStoreError(
            f"Unsupported filter type for pgvector: {type(filter_obj).__name__} "
            "(expected a dict or a Filter-like object with .must/.must_not)."
        )
    for group, negate in ((must, False), (must_not, True)):
        if group is None:
            continue
        conditions = group if isinstance(group, (list, tuple)) else [group]
        where.extend(_condition_sql(c, params, negate) for c in conditions)
    return where


#: First pgvector release with ``hnsw.iterative_scan``. On older servers the
#: GUC prefix is reserved by the extension, so setting it is an error.
_ITERATIVE_SCAN_MIN_VERSION = (0, 8)


class PgVectorProvider(PgVectorLexicalMixin):
    """Vector store provider backed by PostgreSQL + pgvector."""

    #: Whether the server's pgvector supports ``hnsw.iterative_scan``; probed
    #: once per provider on the first filtered search (``None`` = not yet).
    _iterative_scan_ok: bool | None = None

    async def _iterative_scan_supported(self) -> bool:
        """Probe (once) whether the installed pgvector has iterative scans.

        A failed probe is not cached: it answers False for this call only, so
        a transient error cannot disable the feature for the process lifetime.
        """
        if self._iterative_scan_ok is not None:
            return self._iterative_scan_ok
        try:
            async with get_async_cursor() as cur:
                await cur.execute(EXTVERSION_SQL)
                row = await cur.fetchone()
        except Exception as exc:
            logger.debug("pgvector_version_probe_failed", extra={"error": str(exc)})
            return False
        version = version_tuple(str(row[0])) if row else ()
        self._iterative_scan_ok = version >= _ITERATIVE_SCAN_MIN_VERSION
        return self._iterative_scan_ok

    async def _search_settings(self, filtered: bool) -> list[str]:
        """``SET LOCAL`` statements to run ahead of one search.

        Every value is an int from a range-validated setting or a member of a
        ``Literal``, so nothing caller-controlled reaches the statement text.
        """
        config = get_vectorstore_config()
        settings: list[str] = []
        ef_search = int(config.hnsw_ef_search)
        if ef_search > 0:
            settings.append(f"SET LOCAL hnsw.ef_search = {ef_search}")
        mode = config.hnsw_iterative_scan
        if filtered and mode != "off" and await self._iterative_scan_supported():
            settings.append(f"SET LOCAL hnsw.iterative_scan = {mode}")
        return settings

    async def _existing_dimension(self, table: str) -> int | None:
        """Declared width of ``table``'s vector column, or ``None``.

        ``None`` means "no such table/column yet" (first boot) or "width not
        constrained" — neither is a conflict.
        """
        async with get_async_cursor() as cur:
            await cur.execute(_DIMENSION_SQL, (table, _VECTOR_COLUMN))
            row = await cur.fetchone()
        if not row:
            return None
        typmod = int(row[0])
        return typmod if typmod > 0 else None

    async def _assert_dimension(self, table: str, size: int) -> bool:
        """Fail loudly when the live column disagrees with the configuration.

        ``CREATE TABLE IF NOT EXISTS`` is a no-op against an existing table, so
        changing ``VECTORSTORE_EMBEDDING_DIM`` (or the embedding model behind
        it) used to be silent here and surface much later as a per-row insert
        failure, once a batch of documents had already been chunked and
        embedded. Checking the column up front turns that into one clear error
        at collection setup. Returns whether the table was already there.
        """
        existing = await self._existing_dimension(table)
        if existing is not None and existing != size:
            raise EmbeddingDimensionMismatchError(
                f"pgvector collection table {table} stores vector({existing}) "
                f"but the configured embedding dimension is {size}. Re-index "
                f"into a new collection, or set VECTORSTORE_EMBEDDING_DIM="
                f"{existing} to match the existing column."
            )
        return existing is not None

    async def create_collection(
        self, collection_name: str, vector_size: int, **kwargs: Any
    ) -> None:
        """Create the collection table, extension, and HNSW index (idempotent).

        Asserts the existing column width first (see :meth:`_assert_dimension`)
        and builds the HNSW index with the configured ``m`` /
        ``ef_construction``. Note that ``CREATE INDEX IF NOT EXISTS`` will not
        *rebuild* an index that already exists: changing those two settings on
        a populated collection requires dropping the index by hand.
        """
        table = _table(collection_name)
        size = int(vector_size)
        config = get_vectorstore_config()
        hnsw_m = int(config.hnsw_m)
        hnsw_ef_construction = int(config.hnsw_ef_construction)
        try:
            existed = await self._assert_dimension(table, size)
            ddl = (
                "CREATE EXTENSION IF NOT EXISTS vector;\n"
                f"CREATE TABLE IF NOT EXISTS {table} (\n"
                "    id TEXT PRIMARY KEY,\n"
                f"    {_VECTOR_COLUMN} vector({size}) NOT NULL,\n"
                "    payload JSONB NOT NULL DEFAULT '{}'::jsonb\n"
                ");\n"
                f"CREATE INDEX IF NOT EXISTS idx_{table}_hnsw ON {table} "
                "USING hnsw (embedding vector_cosine_ops) "
                f"WITH (m = {hnsw_m}, ef_construction = {hnsw_ef_construction});\n"
                # jsonb_path_ops: smaller/faster GIN variant that supports exactly
                # the @> containment operator every tenant-scoped search ANDs in —
                # without it multi-tenant filtering seq-scans the payload column.
                f"CREATE INDEX IF NOT EXISTS idx_{table}_payload_gin ON {table} "
                "USING gin (payload jsonb_path_ops);"
            )
            async with get_async_cursor() as cur:
                await cur.execute(ddl)
        except VectorStoreError:
            raise
        except Exception as exc:
            raise VectorStoreError(
                f"pgvector collection creation failed for {collection_name!r}: {exc}"
            ) from exc
        logger.info(
            "pgvector collection '%s' ready (%s, hnsw m=%d ef_construction=%d)",
            collection_name,
            table,
            hnsw_m,
            hnsw_ef_construction,
        )
        if not existed and self.wants_lexical(kwargs):
            await self._try_enable_lexical(collection_name)

    async def upsert(
        self, collection_name: str, points: list[dict[str, Any]], **kwargs: Any
    ) -> None:
        """Upsert points (dicts with ``id``, ``vector``, optional ``payload``)."""
        table = _table(collection_name)
        if not points:
            return
        if await self.lexical_ready(collection_name):
            await self._upsert_with_lexical(collection_name, points)
            return
        sql = (
            f"INSERT INTO {table} (id, embedding, payload) "  # noqa: S608  # nosec B608
            "VALUES (%s, %s::vector, %s::jsonb) "
            "ON CONFLICT (id) DO UPDATE SET "
            "embedding = EXCLUDED.embedding, payload = EXCLUDED.payload"
        )
        rows = [
            (
                str(point["id"]),
                _encode_vector(point["vector"]),
                jsoncodec.dumps(point.get("payload", {})).decode(),
            )
            for point in points
        ]
        # executemany: psycopg pipelines the whole batch instead of paying one
        # network round-trip per point on a single connection checkout.
        async with get_async_cursor() as cur:
            await cur.executemany(sql, rows)
        logger.debug(f"Upserted {len(points)} points to '{collection_name}'")

    async def search(
        self,
        collection_name: str,
        query_vector: Sequence[float],
        limit: int = 10,
        **kwargs: Any,
    ) -> list[Any]:
        """Cosine-similarity search.

        Supported kwargs: ``tenant_id`` (always ANDed in — same isolation
        semantics as the Qdrant provider), ``query_filter``/``filter`` (a
        payload-equality dict or a qdrant-style Filter with
        must/must_not FieldConditions), and ``score_threshold`` (minimum
        similarity). Other kwargs (e.g. ``with_payload``) are ignored.

        ``VECTORSTORE_HNSW_EF_SEARCH`` is applied per query so recall is a
        property of this deployment rather than of whatever the DBA left in
        ``postgresql.conf``. A filtered search also gets
        ``VECTORSTORE_HNSW_ITERATIVE_SCAN`` (pgvector >= 0.8), so a selective
        tenant filter still fills ``limit``. ``SET LOCAL`` only takes effect
        inside a transaction and the pool runs in autocommit, so the search
        opens one; with neither setting in play it runs without one.
        """
        table = _table(collection_name)
        encoded = _encode_vector(query_vector)
        params: list[Any] = [encoded]
        where = _filter_where(
            kwargs.get("query_filter", kwargs.get("filter")),
            kwargs.get("tenant_id"),
            params,
        )
        score_threshold = kwargs.get("score_threshold")
        if score_threshold is not None:
            where.append("(1 - (embedding <=> %s::vector)) >= %s")
            params.extend([encoded, float(score_threshold)])
        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        sql = (
            "SELECT id, payload, 1 - (embedding <=> %s::vector) AS score "  # noqa: S608  # nosec B608
            f"FROM {table} {where_sql} "
            "ORDER BY embedding <=> %s::vector LIMIT %s"
        )
        params.extend([encoded, int(limit)])
        # Any WHERE turns the HNSW walk into post-filtering: only ef_search
        # candidates are visited, then filtered, so a selective tenant filter
        # returns a fraction of LIMIT. Iterative scan (pgvector >= 0.8) keeps
        # walking until LIMIT matching rows are found.
        settings = await self._search_settings(filtered=bool(where))
        # The query vector appears three times in the statement; name the
        # placeholders so it crosses the wire once (a 1024-dimension vector is
        # ~20 kB of text), not once per mention.
        sql, bound = bind_vector_once(sql, params, encoded)
        async with get_async_cursor(row_factory=dict_row) as cur:
            if settings:
                rows = await fetch_in_transaction(cur, settings, sql, bound)
            else:
                await cur.execute(sql, bound)
                rows = await cur.fetchall()
        return [
            PgVectorPoint(
                id=row["id"], payload=_row_payload(row), score=float(row["score"])
            )
            for row in rows
            if isinstance(row, dict)
        ]

    async def retrieve(
        self, collection_name: str, point_ids: list[int | str], **kwargs: Any
    ) -> list[Any]:
        """Retrieve points by id, tenant-scoped when ``tenant_id`` is given."""
        table = _table(collection_name)
        params: list[Any] = [[str(pid) for pid in point_ids]]
        where = ["id = ANY(%s)"]
        where += _filter_where(None, kwargs.get("tenant_id"), params)
        sql = (
            f"SELECT id, payload FROM {table} "  # noqa: S608  # nosec B608
            f"WHERE {' AND '.join(where)}"
        )
        async with get_async_cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            rows = await cur.fetchall()
        return [
            PgVectorPoint(id=row["id"], payload=_row_payload(row))
            for row in rows
            if isinstance(row, dict)
        ]

    async def delete(
        self, collection_name: str, point_ids: list[int | str], **kwargs: Any
    ) -> None:
        """Delete points by id."""
        table = _table(collection_name)
        async with get_async_cursor() as cur:
            await cur.execute(
                f"DELETE FROM {table} WHERE id = ANY(%s)",  # noqa: S608  # nosec B608
                ([str(pid) for pid in point_ids],),
            )

    async def scroll(
        self,
        collection_name: str,
        limit: int = 100,
        offset: int | str | None = None,
        **kwargs: Any,
    ) -> Any:
        """Keyset-paginate points; returns ``(points, next_offset)``.

        ``next_offset`` is the last id of a full page (pass it back to
        continue), or ``None`` when the collection is exhausted — the same
        contract as Qdrant's scroll. Supports ``tenant_id`` and
        ``scroll_filter``/``filter`` (dict or qdrant-style Filter), matching
        the Qdrant provider's semantics.
        """
        table = _table(collection_name)
        params: list[Any] = []
        where: list[str] = []
        if offset is not None:
            where.append("id > %s")
            params.append(str(offset))
        where += _filter_where(
            kwargs.get("scroll_filter", kwargs.get("filter")),
            kwargs.get("tenant_id"),
            params,
        )
        where_sql = f"WHERE {' AND '.join(where)} " if where else ""
        sql = f"SELECT id, payload FROM {table} {where_sql}ORDER BY id LIMIT %s"  # noqa: S608  # nosec B608
        params.append(int(limit))
        async with get_async_cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            rows = await cur.fetchall()
        points = [
            PgVectorPoint(id=row["id"], payload=_row_payload(row))
            for row in rows
            if isinstance(row, dict)
        ]
        next_offset = points[-1].id if len(points) == int(limit) and points else None
        return points, next_offset

    async def list_collections(self) -> list[str]:
        """Names of every collection (``vs_*`` table) in the public schema."""
        async with get_async_cursor() as cur:
            await cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' AND left(table_name, 3) = 'vs_'"
            )
            rows = await cur.fetchall()
        return sorted(str(r[0])[3:] for r in rows)

    async def delete_by_filter(
        self, collection_name: str, key: str, value: Any, **kwargs: Any
    ) -> None:
        """Delete points whose payload ``key`` equals ``value`` (tenant-scoped).

        A ``list``/``tuple``/``set`` value means "match ANY of these values" —
        one statement for a whole batch instead of one DELETE per value.
        """
        table = _table(collection_name)
        params: list[Any] = []
        where = [match_fragment(key, value, params, negate=False)]
        where += _filter_where(None, kwargs.get("tenant_id"), params)
        async with get_async_cursor() as cur:
            await cur.execute(
                f"DELETE FROM {table} "  # noqa: S608  # nosec B608
                f"WHERE {' AND '.join(where)}",
                params,
            )


__all__ = ["PgVectorPoint", "PgVectorProvider"]
