"""The keyword index of a pgvector collection: a table beside the collection's.

``lexical_v1_<collection>`` holds, per point, the words it contains (``terms``,
GIN-indexed: finds candidates) and their weights (``weights``: ranks them). Apart
from the collection's table because filling a column there would rewrite every
row and with it the HNSW index. Rows go with their point (``ON DELETE CASCADE``),
so whatever erases a document erases its keywords.

Postgres keeps no document frequencies, so a query counts them for its own
words, among the rows of its own tenant (``tenant_id``): a word is judged rare
among the tenant's own documents. A word in more than ``_COMMON_WORD`` chunks
says little about any of them and is not searched, which is what bounds the cost
of ranking. Counting is not bounded by its ``LIMIT``: a GIN index is read as a
bitmap, a word's whole list of rows first. So a count that reached its limit is
remembered for ``_FULL_TTL`` seconds and not asked again meanwhile.

Terms are also salted with the tenant, so that one index lookup reads mostly the
tenant's own rows. The salt separates nothing by itself: it moves every tenant's
words around one shared space of 2^30 terms, where another tenant can write a
word that lands on any given term. Counted without ``tenant_id``, such rows told
that tenant whether, and how often, a word occurs in someone else's documents,
and enough of them made the word "common" there, dropping it from their search.
"""

from __future__ import annotations

import asyncio
import math
import zlib
from collections.abc import AsyncIterator, Sequence
from functools import cached_property
from typing import Any, Final

from psycopg.rows import dict_row

from baselith.core.cache.local_cache import TTLCache
from baselith.core.observability.logging import get_logger
from baselith.core.services.vectorstore._lexical_store import (
    LexicalCoverage,
    LexicalStore,
)
from baselith.core.services.vectorstore.exceptions import VectorStoreError
from baselith.core.services.vectorstore.lexical import (
    DIMENSIONS,
    LEXICAL_VECTOR,
    WEAK_MATCH,
    encode_document,
    encode_query,
    lexical_text,
)
from baselith.core.services.vectorstore.providers._pgvector_encoding import (
    _encode_points,
    _encode_vector,
)
from baselith.core.services.vectorstore.providers._pgvector_search import (
    EXTVERSION_SQL,
    bind_vector_once,
    fetch_in_transaction,
    version_tuple,
)

logger = get_logger(__name__)

#: Chunks of a tenant holding a word past which the word is left out.
_COMMON_WORD: Final = 1_000
#: Chunks ranked by one query at most, counted from its rarest word on.
_MAX_CANDIDATES: Final = 5_000
#: Where counting the tenant's chunks stops: rarity barely moves beyond.
_CORPUS_CAP: Final = 10_000
#: The term every chunk has (words start at 1): its count is the corpus size.
_ANY: Final = 0
#: Seconds a count that reached its limit is taken as still there. After a large
#: deletion a word stays unsearched, or the corpus looks larger, for that long.
_FULL_TTL: Final = 60.0
#: Such counts remembered at most, over all collections and tenants.
_FULL_MAX: Final = 20_000

#: First release with ``sparsevec``.
_SPARSEVEC_VERSION: Final = (0, 7)

#: The planner does not know how rare a term is and expects ``LIMIT`` to end a
#: sequential scan soon; for a rare term that scan reads the whole table. And a
#: plan reused across queries (a prepared statement's) has forgotten the terms, so
#: it starts from all of the tenant's points instead.
_USE_INDEX: Final = [
    "SET LOCAL enable_seqscan = off",
    "SET LOCAL plan_cache_mode = force_custom_plan",
]

_COUNT_SQL = (
    "SELECT q.term, (SELECT count(*) FROM (SELECT 1 FROM {lexical} l "
    "WHERE l.terms @> ARRAY[q.term] AND l.tenant_id = %(tenant)s LIMIT q.cap) s) "
    "FROM unnest(%(terms)s::int[], %(caps)s::int[]) AS q(term, cap)"
)

#: A keyword table and whether it has the tenant column. One made before that
#: column existed counts as no index: its rows cannot be told apart by tenant.
_PROBE_SQL = (
    "SELECT to_regclass(%(table)s) IS NOT NULL, EXISTS (SELECT 1 FROM pg_attribute "
    "WHERE attrelid = to_regclass(%(lexical)s) AND attname = 'tenant_id' "
    "AND NOT attisdropped)"
)


def _lexical_table(table: str) -> str:
    """The keyword table of ``table`` (``vs_<name>``, already sanitized)."""
    name = f"{LEXICAL_VECTOR}_{table.removeprefix('vs_')}"
    if len(f"idx_{name}") > 63:  # Postgres would truncate it, silently
        raise VectorStoreError(
            f"Collection name too long for a keyword index: {table!r}."
        )
    return name


def _salted(tenant_id: str, terms: list[int]) -> list[int]:
    """``terms`` moved by the tenant's offset (still positive ``int4`` values).

    Keeps a lookup mostly among the tenant's rows; the ``tenant_id`` column is
    what keeps another tenant's rows out.
    """
    salt = zlib.crc32(tenant_id.encode()) & 0x3FFFFFFF
    return [term ^ salt for term in terms]


def _weights(pairs: Sequence[tuple[int, float]]) -> str:
    return f"{{{','.join(f'{i}:{v}' for i, v in pairs)}}}/{DIMENSIONS}"


def _encode_rows(points: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """``id`` / ``tenant`` / ``terms`` / ``weights`` of each ``(id, payload)``."""
    rows = []
    for point_id, payload in points:
        words = encode_document(lexical_text(payload))
        tenant = str(payload.get("tenant_id") or "")
        rows.append(
            {
                "id": point_id,
                "tenant": tenant,
                "terms": _salted(tenant, [_ANY, *words.indices]),
                "weights": _weights(list(zip(*words, strict=True))),
            }
        )
    return rows


def _searched(counts: dict[int, int], terms: dict[int, int]) -> dict[int, float]:
    """The words worth searching and their inverse document frequency.

    Args:
        counts: Chunks holding each salted term, capped.
        terms: Salted term -> term, for the words of the question.
    """
    corpus = max(counts.values(), default=0)
    chosen: dict[int, float] = {}
    candidates = 0
    for term in sorted(terms, key=lambda term: counts.get(term, 0)):
        count = counts.get(term, 0)
        candidates += count
        if count > _COMMON_WORD or candidates > _MAX_CANDIDATES:
            break
        if count:
            rarity = math.log(1 + (corpus - count + 0.5) / (count + 0.5))
            chosen[terms[term]] = round(rarity, 4)
    return chosen


class PgVectorLexicalMixin(LexicalStore):
    """Keyword indexing and search for ``PgVectorProvider``."""

    @cached_property
    def _full_counts(self) -> TTLCache[tuple[str, str, int], bool]:
        """``(keyword table, tenant, salted term)`` whose count reached its limit."""
        return TTLCache(_FULL_MAX, _FULL_TTL, metrics_name="pgvector_full_counts")

    async def _count_terms(
        self, lexical: str, tenant: str, caps: dict[int, int]
    ) -> dict[int, int]:
        """The tenant's chunks holding each salted term, counted up to its cap."""
        from baselith.core.services.vectorstore.providers import pgvector_provider as pg

        keys = [(lexical, tenant, term) for term in caps]
        full = await self._full_counts.get_many(keys)
        known = {
            term: cap
            for (term, cap), is_full in zip(caps.items(), full, strict=True)
            if is_full
        }
        asked = [term for term in caps if term not in known]
        if not asked:
            return known
        async with pg.get_async_cursor() as cur:
            rows = await fetch_in_transaction(
                cur,
                _USE_INDEX,
                _COUNT_SQL.format(lexical=lexical),
                {
                    "terms": asked,
                    "caps": [caps[term] for term in asked],
                    "tenant": tenant,
                },
            )
        counts = dict(rows)
        await self._full_counts.set_many(
            [
                ((lexical, tenant, term), True)
                for term, count in counts.items()
                if count >= caps[term]
            ]
        )
        return known | counts

    async def _probe_lexical(self, collection_name: str) -> bool | None:
        from baselith.core.services.vectorstore.providers import pgvector_provider as pg

        table = pg._table(collection_name)
        async with pg.get_async_cursor() as cur:
            await cur.execute(
                _PROBE_SQL, {"table": table, "lexical": _lexical_table(table)}
            )
            row = await cur.fetchone()
        if not row or row[0] is not True:
            return None
        return row[1] is True

    async def enable_lexical(self, collection_name: str) -> None:
        """See :meth:`LexicalStore.enable_lexical`. Needs pgvector 0.7."""
        from baselith.core.services.vectorstore.providers import pgvector_provider as pg

        table = pg._table(collection_name)
        lexical = _lexical_table(table)
        try:
            async with pg.get_async_cursor() as cur:
                await cur.execute(EXTVERSION_SQL)
                row = await cur.fetchone()
                version = version_tuple(str(row[0])) if row else ()
                if version < _SPARSEVEC_VERSION:
                    raise VectorStoreError(
                        "A keyword index needs pgvector 0.7 or newer (installed: "
                        f"{row[0] if row else 'none'}); after upgrading the server "
                        "run ALTER EXTENSION vector UPDATE."
                    )
                await cur.execute(
                    f"CREATE TABLE IF NOT EXISTS {lexical} ("  # noqa: S608  # nosec B608
                    f"id TEXT PRIMARY KEY REFERENCES {table} (id) ON DELETE CASCADE, "
                    "tenant_id TEXT, "
                    f"terms INT[] NOT NULL, weights sparsevec({DIMENSIONS}) NOT NULL); "
                    # A table from before the column: its rows take the tenant
                    # of their point. Until then they have none and match no one.
                    f"ALTER TABLE {lexical} ADD COLUMN IF NOT EXISTS tenant_id TEXT; "
                    f"UPDATE {lexical} l SET tenant_id = "
                    f"coalesce(p.payload->>'tenant_id', '') FROM {table} p "
                    "WHERE p.id = l.id AND l.tenant_id IS NULL; "
                    f"CREATE INDEX IF NOT EXISTS idx_{lexical} "
                    f"ON {lexical} USING gin (terms)"
                )
        except VectorStoreError:
            raise
        except Exception as exc:
            raise VectorStoreError(
                f"Could not add a keyword index to '{collection_name}': {exc}"
            ) from exc
        self._remember_lexical(collection_name, True)

    async def _try_enable_lexical(self, collection_name: str) -> None:
        """Index a new collection's keywords; without them it still works."""
        try:
            await self.enable_lexical(collection_name)
        except VectorStoreError as exc:
            logger.warning(f"Collection created without a keyword index: {exc}")

    async def _upsert_with_lexical(
        self, collection_name: str, points: list[dict[str, Any]]
    ) -> None:
        """Write points and their keywords, each pair in one statement."""
        from baselith.core.services.vectorstore.providers import pgvector_provider as pg

        table = pg._table(collection_name)
        rows, encoded = await asyncio.gather(
            asyncio.to_thread(
                _encode_rows, [(str(p["id"]), p.get("payload") or {}) for p in points]
            ),
            asyncio.to_thread(_encode_points, points),
        )
        for row, (_, vector, payload) in zip(rows, encoded, strict=True):
            row["vector"], row["payload"] = vector, payload
        sql = (
            f"WITH point AS (INSERT INTO {table} (id, embedding, payload) "  # noqa: S608  # nosec B608
            "VALUES (%(id)s, %(vector)s::vector, %(payload)s::jsonb) "
            "ON CONFLICT (id) DO UPDATE SET embedding = EXCLUDED.embedding, "
            "payload = EXCLUDED.payload RETURNING id) "
            f"INSERT INTO {_lexical_table(table)} (id, tenant_id, terms, weights) "
            "SELECT id, %(tenant)s, %(terms)s::int[], %(weights)s::sparsevec "
            "FROM point ON CONFLICT (id) DO UPDATE SET tenant_id = EXCLUDED.tenant_id, "
            "terms = EXCLUDED.terms, weights = EXCLUDED.weights"
        )
        try:
            async with pg.get_async_cursor() as cur:
                await cur.executemany(sql, rows)
        except Exception:
            self.forget_lexical(collection_name)
            raise

    async def encode_missing(
        self, collection_name: str, batch_size: int = 256
    ) -> AsyncIterator[int]:
        """See :meth:`LexicalStore.encode_missing`."""
        from baselith.core.services.vectorstore.providers import pgvector_provider as pg

        table = pg._table(collection_name)
        lexical = _lexical_table(table)
        after = ""
        while True:
            async with pg.get_async_cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    f"SELECT p.id, p.payload FROM {table} p WHERE p.id > %s "  # noqa: S608  # nosec B608
                    f"AND NOT EXISTS (SELECT 1 FROM {lexical} l WHERE l.id = p.id) "
                    "ORDER BY p.id LIMIT %s",
                    (after, batch_size),
                )
                found = await cur.fetchall()
            if not found:
                return
            rows = await asyncio.to_thread(
                _encode_rows, [(row["id"], pg._row_payload(row)) for row in found]
            )
            async with pg.get_async_cursor() as cur:
                await cur.executemany(
                    # The point may be gone, or written again with its keywords,
                    # since it was read.
                    f"INSERT INTO {lexical} (id, tenant_id, terms, weights) "  # noqa: S608  # nosec B608
                    "SELECT id, %(tenant)s, %(terms)s::int[], %(weights)s::sparsevec "
                    f"FROM {table} WHERE id = %(id)s FOR KEY SHARE "
                    "ON CONFLICT (id) DO NOTHING",
                    rows,
                )
            after = found[-1]["id"]
            yield len(rows)

    async def lexical_coverage(self, collection_name: str) -> LexicalCoverage:
        """See :meth:`LexicalStore.lexical_coverage`."""
        from baselith.core.services.vectorstore.providers import pgvector_provider as pg

        table = pg._table(collection_name)
        indexed = (
            f"(SELECT count(*) FROM {_lexical_table(table)})"  # noqa: S608  # nosec B608
            if await self.lexical_ready(collection_name)
            else "0"
        )
        async with pg.get_async_cursor() as cur:
            await cur.execute(f"SELECT count(*), {indexed} FROM {table}")  # noqa: S608  # nosec B608
            points, encoded = await cur.fetchone()
        return LexicalCoverage(points, points - encoded)

    async def lexical_search(
        self,
        collection_name: str,
        query_vector: Sequence[float],
        query_text: str,
        limit: int,
        **kwargs: Any,
    ) -> list[Any]:
        """See :meth:`LexicalStore.lexical_search`.

        Without a tenant there are no rows to read, so nothing is found.
        """
        from baselith.core.services.vectorstore.providers import pgvector_provider as pg

        tenant = kwargs.get("tenant_id")
        words = encode_query(query_text)
        if not tenant or not words:
            return []
        table = pg._table(collection_name)
        lexical = _lexical_table(table)
        terms = dict(zip(_salted(tenant, words), words, strict=True))
        caps = dict.fromkeys(terms, _COMMON_WORD + 1)
        caps[_salted(tenant, [_ANY])[0]] = _CORPUS_CAP
        weights = _searched(await self._count_terms(lexical, tenant, caps), terms)
        if not weights:
            return []

        encoded = _encode_vector(query_vector)
        params: list[Any] = [
            encoded,
            _weights(sorted(weights.items())),
            _salted(tenant, list(weights)),
            tenant,
        ]
        where = pg._filter_where(
            kwargs.get("query_filter", kwargs.get("filter")), tenant, params
        )
        params.append(limit)
        threshold = kwargs.get("score_threshold")
        floor = ""
        if threshold is not None:
            floor = "WHERE 1 - (p.embedding <=> %s::vector) >= %s "
            params.extend([encoded, float(threshold)])
        sql = (
            "SELECT p.id, p.payload, 1 - (p.embedding <=> %s::vector) AS score, "  # noqa: S608  # nosec B608
            "best.distance FROM ("
            "SELECT l.id, l.weights <#> %s::sparsevec AS distance "
            f"FROM {lexical} l JOIN {table} USING (id) "
            f"WHERE l.terms && %s::int[] AND l.tenant_id = %s "
            f"AND {' AND '.join(where)} "
            f"ORDER BY distance, l.id LIMIT %s) best JOIN {table} p USING (id) "
            f"{floor}ORDER BY best.distance, best.id"
        )
        sql, bound = bind_vector_once(sql, params, encoded)
        async with pg.get_async_cursor(row_factory=dict_row) as cur:
            rows = await fetch_in_transaction(cur, _USE_INDEX, sql, bound)
        # ``<#>`` is the negated product: the smaller, the better the match.
        return [
            pg.PgVectorPoint(
                id=row["id"], payload=pg._row_payload(row), score=float(row["score"])
            )
            for row in rows
            if row["distance"] <= rows[0]["distance"] * WEAK_MATCH
        ]


__all__ = ["PgVectorLexicalMixin"]
