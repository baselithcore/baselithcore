"""One pgvector search on the wire: the vector once, the settings in one message.

A search used to bind the query vector three times (select list, ``ORDER BY``,
score threshold: ~20 kB of text each at 1024 dimensions) and spend a round trip
each on ``BEGIN``, two ``SET LOCAL`` and ``COMMIT``. The vector is now one named
parameter psycopg sends as a single ``$1``, and the settings ride in the message
that opens the transaction. These tests pin both, and that the transaction never
outlives the call or borrows the one a row-level-security checkout holds.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from psycopg.pq import TransactionStatus

from baselith.core.services.vectorstore.providers._pgvector_search import (
    bind_vector_once,
    fetch_in_transaction,
)
from baselith.core.services.vectorstore.providers.pgvector_provider import (
    PgVectorProvider,
)

pytestmark = [pytest.mark.unit]

VECTOR = "[0.1,0.2,0.3]"


# --------------------------------------------------------------------------- #
# Binding the vector once
# --------------------------------------------------------------------------- #


def test_the_vector_is_one_parameter_however_often_the_statement_names_it() -> None:
    sql, bound = bind_vector_once(
        "SELECT 1 - (e <=> %s::vector) FROM t WHERE x = %s AND (1 - (e <=> %s::vector)) >= %s "
        "ORDER BY e <=> %s::vector LIMIT %s",
        [VECTOR, "tenant", VECTOR, 0.5, VECTOR, 10],
        VECTOR,
    )

    assert sql.count("%(q)s") == 3
    assert list(bound.values()).count(VECTOR) == 1
    assert bound == {"q": VECTOR, "p1": "tenant", "p2": 0.5, "p3": 10}
    assert "%s" not in sql


def test_a_value_equal_to_the_vector_text_is_not_mistaken_for_it() -> None:
    """Identity, not equality: a payload filter that happens to match stays its own."""
    twin = "".join(["[0.1,", "0.2,0.3]"])  # equal text, different object
    assert twin == VECTOR and twin is not VECTOR

    _, bound = bind_vector_once("SELECT %s, %s", [VECTOR, twin], VECTOR)

    assert bound == {"q": VECTOR, "p1": twin}


def test_a_statement_without_the_vector_still_binds_everything() -> None:
    sql, bound = bind_vector_once("SELECT %s, %s", ["a", "b"], VECTOR)

    assert sql == "SELECT %(p1)s, %(p2)s" and bound["p2"] == "b"


# --------------------------------------------------------------------------- #
# The transaction
# --------------------------------------------------------------------------- #


def _cursor(status: TransactionStatus, rows: list[Any] | None = None) -> MagicMock:
    cursor = MagicMock()
    cursor.execute = AsyncMock()
    cursor.fetchall = AsyncMock(return_value=rows if rows is not None else [{"id": 1}])
    connection = MagicMock()
    connection.info.transaction_status = status
    connection.commit = AsyncMock()
    connection.rollback = AsyncMock()
    log: list[str] = []

    @asynccontextmanager
    async def _nested():
        log.append("nested-begin")
        yield
        log.append("nested-commit")

    connection.transaction = _nested
    connection.nested_log = log
    cursor.connection = connection
    return cursor


SETTINGS = [
    "SET LOCAL hnsw.ef_search = 80",
    "SET LOCAL hnsw.iterative_scan = relaxed_order",
]


async def test_on_an_idle_connection_the_settings_ride_with_the_begin() -> None:
    cursor = _cursor(TransactionStatus.IDLE)

    rows = await fetch_in_transaction(cursor, SETTINGS, "SELECT 1", {"q": VECTOR})

    first, second = (call.args for call in cursor.execute.call_args_list)
    assert first == (
        "BEGIN; SET LOCAL hnsw.ef_search = 80; "
        "SET LOCAL hnsw.iterative_scan = relaxed_order",
    )
    assert second == ("SELECT 1", {"q": VECTOR})
    cursor.connection.commit.assert_awaited_once()
    cursor.connection.rollback.assert_not_awaited()
    assert rows == [{"id": 1}]
    assert cursor.connection.nested_log == []  # no second BEGIN


async def test_a_failing_query_rolls_the_transaction_back_and_raises() -> None:
    cursor = _cursor(TransactionStatus.IDLE)
    cursor.execute.side_effect = [None, RuntimeError("canceling statement")]

    with pytest.raises(RuntimeError, match="canceling statement"):
        await fetch_in_transaction(cursor, SETTINGS, "SELECT 1", {})

    cursor.connection.rollback.assert_awaited_once()
    cursor.connection.commit.assert_not_awaited()


async def test_a_cancelled_search_still_releases_its_transaction() -> None:
    import asyncio

    cursor = _cursor(TransactionStatus.IDLE)
    cursor.execute.side_effect = [None, asyncio.CancelledError()]

    with pytest.raises(asyncio.CancelledError):
        await fetch_in_transaction(cursor, SETTINGS, "SELECT 1", {})

    cursor.connection.rollback.assert_awaited_once()


async def test_inside_an_open_transaction_the_settings_nest_and_nothing_is_committed() -> (
    None
):
    """``DB_RLS_TENANT_SCOPE=transaction`` holds one for the whole checkout.

    Committing it would end the transaction the tenant binding lives in.
    """
    cursor = _cursor(TransactionStatus.INTRANS)

    await fetch_in_transaction(cursor, SETTINGS, "SELECT 1", {})

    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert statements == [*SETTINGS, "SELECT 1"]
    assert cursor.connection.nested_log == ["nested-begin", "nested-commit"]
    cursor.connection.commit.assert_not_awaited()
    cursor.connection.rollback.assert_not_awaited()


# --------------------------------------------------------------------------- #
# Through the provider
# --------------------------------------------------------------------------- #


def _provider_cursor(status: TransactionStatus) -> MagicMock:
    cursor = _cursor(status, rows=[{"id": "p1", "payload": {}, "score": 0.9}])
    return cursor


def _patched(cursor: MagicMock):
    @asynccontextmanager
    async def _ctx(*_a: Any, **_k: Any):
        yield cursor

    return patch(
        "baselith.core.services.vectorstore.providers.pgvector_provider.get_async_cursor",
        _ctx,
    )


async def test_search_sends_the_vector_once_and_opens_its_transaction_in_one_message() -> (
    None
):
    cursor = _provider_cursor(TransactionStatus.IDLE)
    with _patched(cursor):
        hits = await PgVectorProvider().search(
            "docs", [0.1, 0.2], limit=5, tenant_id="acme", score_threshold=0.5
        )

    assert [h.id for h in hits] == ["p1"]
    # (the first filtered search of a provider also probes the pgvector version)
    calls = [
        call.args
        for call in cursor.execute.call_args_list
        if "pg_extension" not in call.args[0]
    ]
    opening, query = calls
    assert opening[0].startswith("BEGIN; SET LOCAL hnsw.ef_search")
    sql, bound = query
    assert sql.count("%(q)s") == 3  # select list, score threshold, ORDER BY
    assert sum(1 for v in bound.values() if v == "[0.1,0.2]") == 1
    assert bound["p3"] == 5 or 5 in bound.values()  # the LIMIT
    cursor.connection.commit.assert_awaited_once()


async def test_search_with_no_settings_opens_no_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from baselith.core.config.vectorstore import VectorStoreConfig

    monkeypatch.setattr(
        "baselith.core.services.vectorstore.providers.pgvector_provider."
        "get_vectorstore_config",
        lambda: VectorStoreConfig(hnsw_ef_search=0),
    )
    cursor = _provider_cursor(TransactionStatus.IDLE)
    with _patched(cursor):
        await PgVectorProvider().search("docs", [0.1, 0.2], limit=5)

    assert cursor.execute.await_count == 1
    cursor.connection.commit.assert_not_awaited()
