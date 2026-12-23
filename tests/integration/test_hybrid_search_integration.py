"""Integration test: keyword indexing and search on real Qdrant and pgvector.

Opt-in like the suites of the two providers: ``BASELITH_TEST_REAL_QDRANT=1`` for
the one, ``BASELITH_TEST_REAL_DB=1`` for the other.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from baselith.core.context import reset_tenant_context, set_tenant_context
from tests.integration.lexical_contract import (
    POINTS,
    check_search,
    check_upgrade,
    check_writes,
    found,
    point,
)

from .test_pgvector_integration import _pg_available
from .test_qdrant_integration import _enabled as _qdrant_enabled

pytestmark = [pytest.mark.integration]


async def _drop(store: Any, name: str) -> None:
    if hasattr(store, "client"):
        await store.client.delete_collection(name)
        return
    from baselith.core.db.connection import get_async_cursor

    async with get_async_cursor() as cur:
        await cur.execute(f"DROP TABLE IF EXISTS lexical_v1_{name}")
        await cur.execute(f"DROP TABLE IF EXISTS vs_{name}")


@pytest.fixture(params=["qdrant", "pgvector"])
async def store(request: pytest.FixtureRequest) -> AsyncIterator[tuple[Any, str]]:
    provider: Any
    if request.param == "qdrant":
        if not _qdrant_enabled():
            pytest.skip("set BASELITH_TEST_REAL_QDRANT=1 (and run Qdrant) to enable")
        from baselith.core.config import get_vectorstore_config
        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        config = get_vectorstore_config()
        provider = QdrantProvider(host=config.host, port=config.port, timeout=10)
    else:
        if not await _pg_available():
            pytest.skip("PostgreSQL not reachable (docker compose up -d postgres)")
        from baselith.core.services.vectorstore.providers.pgvector_provider import (
            PgVectorProvider,
        )

        provider = PgVectorProvider()
    name = f"it_{uuid.uuid4().hex[:10]}"
    token = set_tenant_context("t1")
    try:
        yield provider, name
    finally:
        await _drop(provider, name)
        if hasattr(provider, "client"):
            await provider.client.close()
        reset_tenant_context(token)


async def test_a_new_collection_indexes_every_write(store: tuple[Any, str]) -> None:
    provider, name = store
    await provider.create_collection(name, 3, lexical=True)
    await provider.upsert(name, POINTS)
    await check_search(provider, name)
    await check_writes(provider, name)


async def test_an_existing_collection_is_upgraded(store: tuple[Any, str]) -> None:
    provider, name = store
    await provider.create_collection(name, 3, lexical=False)
    await provider.upsert(name, POINTS)
    await check_upgrade(provider, name)
    await check_writes(provider, name)


async def test_a_code_among_its_neighbours(store: tuple[Any, str]) -> None:
    provider, name = store
    await provider.create_collection(name, 3, lexical=True)
    await provider.upsert(
        name, [point(n, f"error ERR-{4000 + n} in the gateway") for n in range(1, 200)]
    )
    assert await found(provider, name, "what is error ERR-4007") == ["d7"]


async def test_another_tenants_rows_do_not_count_for_this_one(
    store: tuple[Any, str],
) -> None:
    """Two tenants write into one space of terms, so one can land on the other's.

    Rows of ``t2`` are put on the very term of a word of ``t1``, more of them
    than a "common" word has: counted together they dropped the word from
    ``t1``'s search. pgvector only: Qdrant keeps each tenant's vectors apart
    in the query filter.
    """
    provider, name = store
    if hasattr(provider, "client"):
        pytest.skip("the shared term space is the pgvector side table's")
    from baselith.core.db.connection import get_async_cursor
    from baselith.core.services.vectorstore.lexical import encode_query
    from baselith.core.services.vectorstore.providers import _pgvector_lexical as lx

    await provider.create_collection(name, 3, lexical=True)
    await provider.upsert(
        name, [point(n, f"error ERR-{4000 + n} in the gateway") for n in range(1, 30)]
    )
    await provider.upsert(
        name, [point(1000 + n, "filler", tenant="t2") for n in range(1200)]
    )
    landed = lx._salted("t1", [0, *encode_query("ERR-4007")])
    async with get_async_cursor() as cur:
        await cur.execute(
            f"UPDATE lexical_v1_{name} SET terms = %s::int[] WHERE tenant_id = 't2'",
            (landed,),
        )
    assert await found(provider, name, "what is error ERR-4007") == ["d7"]
    assert await found(provider, name, "ERR-4007", tenant="t2") == []
