"""The pgvector keyword index: what is asked of Postgres, and the arithmetic.

What Postgres answers is covered by
``tests/integration/test_hybrid_search_integration.py``.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.services.vectorstore import _lexical_store
from baselith.core.services.vectorstore.exceptions import VectorStoreError
from baselith.core.services.vectorstore.lexical import encode_query
from baselith.core.services.vectorstore.providers import _pgvector_lexical as lexical
from baselith.core.services.vectorstore.providers import pgvector_provider as pg
from tests.integration.lexical_contract import POINTS, VECTOR

pytestmark = [pytest.mark.unit]


class _Database:
    """Answers each statement with the first rule whose text it contains."""

    def __init__(self) -> None:
        self.rules: dict[str, Any] = {"to_regclass": [(True, True)]}
        self.ran: list[tuple[str, Any]] = []
        self.many: list[tuple[str, list[Any]]] = []

    @asynccontextmanager
    async def cursor(self, **_: Any) -> Any:
        yield self

    async def execute(self, sql: str, params: Any = None) -> None:
        self.ran.append((sql, params))
        answer = next((a for text, a in self.rules.items() if text in sql), [])
        if isinstance(answer, Exception):
            raise answer
        self.rows = answer

    async def executemany(self, sql: str, rows: Any) -> None:
        self.many.append((sql, list(rows)))
        if "upsert" in self.rules:
            raise self.rules["upsert"]

    async def fetchone(self) -> Any:
        return self.rows[0] if self.rows else None

    async def fetchall(self) -> Any:
        return self.rows

    def sql(self, text: str) -> list[str]:
        return [sql for sql, _ in self.ran if text in sql]


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Database]:
    database = _Database()

    async def in_transaction(cur: Any, settings: Any, sql: str, params: Any) -> Any:
        assert "SET LOCAL enable_seqscan = off" in settings
        await cur.execute(sql, params)
        return await cur.fetchall()

    monkeypatch.setattr(pg, "get_async_cursor", database.cursor)
    monkeypatch.setattr(lexical, "fetch_in_transaction", in_transaction)
    yield database


@pytest.fixture
def store() -> pg.PgVectorProvider:
    return pg.PgVectorProvider()


async def test_a_write_carries_its_keywords_in_the_same_statement(
    db: _Database, store: pg.PgVectorProvider
) -> None:
    await store.upsert("docs", POINTS)
    [(sql, rows)] = db.many
    assert "INSERT INTO vs_docs" in sql and "INSERT INTO lexical_v1_docs" in sql
    assert [row["id"] for row in rows] == [p["id"] for p in POINTS]
    assert "(id, tenant_id, terms, weights)" in sql and "%(tenant)s" in sql
    assert [row["tenant"] for row in rows] == [
        p["payload"]["tenant_id"] for p in POINTS
    ]
    assert rows[1]["weights"].endswith("/1000000000")
    assert len(rows[5]["terms"]) == 1 and rows[5]["weights"] == "{}/1000000000"


async def test_a_collection_without_an_index_is_written_as_before(
    db: _Database, store: pg.PgVectorProvider
) -> None:
    db.rules["to_regclass"] = [(True, False)]
    await store.upsert("docs", POINTS)
    [(sql, _)] = db.many
    assert "lexical" not in sql


async def test_a_failed_write_forgets_what_it_knew(
    db: _Database, store: pg.PgVectorProvider
) -> None:
    db.rules["upsert"] = RuntimeError("relation does not exist")
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await store.upsert("docs", POINTS)
    assert len(db.sql("to_regclass")) == 2


def test_the_salt_moves_terms_but_separates_no_one() -> None:
    words = encode_query("one two three")
    first, second = (lexical._salted(t, words) for t in ("t1", "t2"))
    assert not set(first) & set(second)
    assert all(0 <= term < 2**31 for term in [*first, *second])
    # Both tenants write into one space: for any term of the first there is a
    # term the second can write that lands on it. Only ``tenant_id`` tells the
    # rows apart, which is why every statement that reads them names it.
    [mine] = lexical._salted("t1", [words[0]])
    [offset] = lexical._salted("t2", [0])
    assert lexical._salted("t2", [mine ^ offset]) == [mine]


async def test_a_count_reads_only_the_tenants_own_rows(
    db: _Database, store: pg.PgVectorProvider
) -> None:
    """Counted across tenants, a word another tenant planted on the same term
    said whether this tenant's documents hold it, and could make it "common"
    here, which drops it from the search."""
    db.rules["unnest"] = []
    await store.lexical_search("docs", VECTOR, "gateway", 5, tenant_id="t1")
    [(sql, params)] = db.ran
    assert "l.tenant_id = %(tenant)s" in sql
    assert params["tenant"] == "t1"


async def test_a_table_without_the_tenant_column_is_no_index(
    db: _Database, store: pg.PgVectorProvider
) -> None:
    """Its rows cannot be told apart by tenant, so nothing reads or writes it
    until ``enable_lexical`` has added the column and filled it."""
    db.rules["to_regclass"] = [(True, False)]
    assert await store.lexical_ready("docs") is False
    [(sql, params)] = db.ran
    assert "attname = 'tenant_id'" in sql
    assert params == {"table": "vs_docs", "lexical": "lexical_v1_docs"}

    db.rules["extversion"] = [("0.8.1",)]
    await store.enable_lexical("docs")
    upgrade = db.ran[-1][0]
    assert "ADD COLUMN IF NOT EXISTS tenant_id" in upgrade
    assert "WHERE p.id = l.id AND l.tenant_id IS NULL" in upgrade


def test_common_words_are_not_searched() -> None:
    terms = {10: 1, 20: 2, 30: 3, 40: 4}
    counts = {10: 1_001, 20: 5, 30: 900, 40: 0, 99: 10_000}
    chosen = lexical._searched(counts, terms)
    assert list(chosen) == [2, 3]
    assert chosen[2] == round(math.log(1 + (10_000 - 5 + 0.5) / 5.5), 4) > chosen[3]


def test_the_rarest_words_fill_the_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lexical, "_MAX_CANDIDATES", 100)
    counts = {10: 60, 20: 50, 30: 30, 99: 500}
    assert list(lexical._searched(counts, {10: 1, 20: 2, 30: 3})) == [3, 2]


async def test_a_search_asks_twice_and_drops_weak_matches(
    db: _Database, store: pg.PgVectorProvider
) -> None:
    [word] = encode_query("gateway")
    [term] = lexical._salted("t1", [word])
    corpus = lexical._salted("t1", [0])[0]
    db.rules["unnest"] = [(term, 3), (corpus, 50)]
    db.rules["best.distance"] = [
        {"id": i, "payload": {"n": i}, "score": 0.4, "distance": d}
        for i, d in (("a", -4.0), ("b", -2.0), ("c", -1.9))
    ]
    hits = await store.lexical_search(
        "docs", VECTOR, "gateway", 7, tenant_id="t1", score_threshold=0.2
    )
    assert [(h.id, h.score) for h in hits] == [("a", 0.4), ("b", 0.4)]
    sql, params = db.ran[-1]
    assert "payload @>" in sql and '{"tenant_id":"t1"}' in params.values()
    assert "l.tenant_id = " in sql and "t1" in params.values()
    assert [term] in params.values() and {7, 0.2} <= {
        v for v in params.values() if isinstance(v, (int, float))
    }


@pytest.mark.parametrize(("text", "tenant"), [("?!", "t1"), ("gateway", None)])
async def test_nothing_to_search(
    db: _Database, store: pg.PgVectorProvider, text: str, tenant: str | None
) -> None:
    assert await store.lexical_search("docs", VECTOR, text, 5, tenant_id=tenant) == []
    assert db.ran == []


async def test_a_count_that_reached_its_limit_is_not_asked_again(
    db: _Database, store: pg.PgVectorProvider
) -> None:
    """Counting a frequent word reads its whole list of rows, whatever the LIMIT."""
    words = encode_query("gateway timeout")
    rare, common = lexical._salted("t1", words)
    [corpus] = lexical._salted("t1", [0])
    db.rules["unnest"] = [(rare, 3), (common, 1_001), (corpus, 10_000)]
    db.rules["best.distance"] = []

    async def asked(tenant: str) -> tuple[Any, Any]:
        db.ran.clear()
        await store.lexical_search(
            "docs", VECTOR, "gateway timeout", 5, tenant_id=tenant
        )
        count, search = db.ran
        return count[1], search[1]

    first, searched = await asked("t1")
    assert first["terms"] == [rare, common, corpus]
    assert first["caps"] == [1_001, 1_001, 10_000]
    again, searched_again = await asked("t1")
    assert again == {"terms": [rare], "caps": [1_001], "tenant": "t1"}
    assert searched_again == searched  # same words, same rarity

    [other] = lexical._salted("t2", [words[0]])
    db.rules["unnest"] = [(other, 1)]
    counted, _ = await asked("t2")
    assert len(counted["terms"]) == 3  # what one tenant has says nothing of another


async def test_a_question_of_common_words_only_asks_nothing(
    db: _Database, store: pg.PgVectorProvider
) -> None:
    [term] = lexical._salted("t1", encode_query("gateway"))
    [corpus] = lexical._salted("t1", [0])
    db.rules["unnest"] = [(term, 1_001), (corpus, 10_000)]
    for _ in range(2):
        assert not await store.lexical_search(
            "docs", VECTOR, "gateway", 5, tenant_id="t1"
        )
    assert len(db.ran) == 1


async def test_unknown_words_end_the_search(
    db: _Database, store: pg.PgVectorProvider
) -> None:
    db.rules["unnest"] = []
    assert await store.lexical_search("docs", VECTOR, "x", 5, tenant_id="t1") == []
    assert len(db.ran) == 1


@pytest.mark.parametrize("installed", ["0.6.2", None])
async def test_an_old_extension_is_named(
    db: _Database, store: pg.PgVectorProvider, installed: str | None
) -> None:
    db.rules["extversion"] = [(installed,)] if installed else []
    with pytest.raises(VectorStoreError, match=r"pgvector 0\.7"):
        await store.enable_lexical("docs")
    assert not db.sql("CREATE TABLE")


async def test_a_refused_statement_names_the_collection(
    db: _Database, store: pg.PgVectorProvider
) -> None:
    db.rules["extversion"] = [("0.8.1",)]
    db.rules["CREATE TABLE"] = RuntimeError("permission denied")
    with pytest.raises(VectorStoreError, match="'docs': permission denied"):
        await store.enable_lexical("docs")


async def test_a_name_postgres_would_cut_is_refused(
    db: _Database, store: pg.PgVectorProvider
) -> None:
    with pytest.raises(VectorStoreError, match="too long"):
        await store.enable_lexical("c" * 49)


@pytest.mark.parametrize(
    ("existing", "flag", "options", "expected"),
    [
        (None, True, {}, 1),
        (None, False, {}, 0),
        (None, True, {"lexical": False}, 0),
        (3, True, {}, 0),
    ],
)
async def test_only_a_new_table_gets_an_index_on_its_own(
    db: _Database,
    store: pg.PgVectorProvider,
    monkeypatch: pytest.MonkeyPatch,
    existing: int | None,
    flag: bool,
    options: dict[str, Any],
    expected: int,
) -> None:
    monkeypatch.setattr(
        _lexical_store,
        "get_vectorstore_config",
        lambda: SimpleNamespace(hybrid_search=flag),
    )
    db.rules["atttypmod"] = [(existing,)] if existing else []
    db.rules["extversion"] = [("0.8.1",)]
    await store.create_collection("docs", 3, **options)
    assert len(db.sql("lexical_v1_docs")) == expected


async def test_a_new_collection_works_without_the_index(
    db: _Database, store: pg.PgVectorProvider
) -> None:
    db.rules["extversion"] = [("0.6.0",)]
    await store.create_collection("docs", 3, lexical=True)
    assert db.sql("CREATE TABLE IF NOT EXISTS vs_docs")
