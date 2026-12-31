"""The Qdrant keyword index, on Qdrant's own in-process engine."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from qdrant_client import models

from baselith.core.services.vectorstore import _lexical_store
from baselith.core.services.vectorstore.exceptions import VectorStoreError
from baselith.core.services.vectorstore.lexical import LEXICAL_VECTOR
from baselith.core.services.vectorstore.providers.qdrant_provider import QdrantProvider
from tests.integration.lexical_contract import (
    POINTS,
    VECTOR,
    check_search,
    check_upgrade,
    check_writes,
    found,
    point,
)

pytestmark = [pytest.mark.unit]


@pytest.fixture
async def store() -> AsyncIterator[QdrantProvider]:
    provider = QdrantProvider(mode="embedded")
    yield provider
    await provider.client.close()


def _flag(monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    monkeypatch.setattr(
        _lexical_store,
        "get_vectorstore_config",
        lambda: SimpleNamespace(hybrid_search=on),
    )


async def test_a_new_collection_indexes_every_write(store: QdrantProvider) -> None:
    await store.create_collection("docs", 3, lexical=True)
    await store.upsert("docs", POINTS)
    await check_search(store, "docs")
    await check_writes(store, "docs")


async def test_an_existing_collection_is_upgraded(store: QdrantProvider) -> None:
    await store.create_collection("docs", 3, lexical=False)
    await store.upsert("docs", POINTS)
    await check_upgrade(store, "docs")


@pytest.mark.parametrize(
    ("flag", "options", "expected"),
    [
        (False, {}, False),
        (True, {}, True),
        (True, {"lexical": False}, False),
        (False, {"lexical": True}, True),
    ],
)
async def test_which_new_collections_get_an_index(
    store: QdrantProvider,
    monkeypatch: pytest.MonkeyPatch,
    flag: bool,
    options: dict[str, Any],
    expected: bool,
) -> None:
    _flag(monkeypatch, flag)
    await store.create_collection("docs", 3, **options)
    store.forget_lexical("docs")
    assert await store.lexical_ready("docs") is expected


async def test_boot_does_not_change_an_existing_collection(
    store: QdrantProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _flag(monkeypatch, False)
    await store.create_collection("docs", 3)
    _flag(monkeypatch, True)
    await store.create_collection("docs", 3)
    store.forget_lexical("docs")
    assert not await store.lexical_ready("docs")


async def test_a_collection_made_again_is_known_at_once(
    store: QdrantProvider,
) -> None:
    # Within the lifetime of the "no" the first one left behind.
    await store.create_collection("docs", 3, lexical=False)
    assert not await store.lexical_ready("docs")
    await store.client.delete_collection("docs")
    await store.create_collection("docs", 3, lexical=True)
    assert await store.lexical_ready("docs")


async def test_a_missing_collection_is_not_ready(store: QdrantProvider) -> None:
    assert not await store.lexical_ready("nowhere")


async def test_a_point_rewritten_meanwhile_keeps_its_new_words(
    store: QdrantProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.create_collection("docs", 3, lexical=False)
    await store.upsert("docs", [point(1, "old words")])
    await store.enable_lexical("docs")
    read = store.client.scroll

    async def scroll_then_rewrite(*args: Any, **kwargs: Any) -> Any:
        page = await read(*args, **kwargs)
        await store.upsert("docs", [point(1, "fresh text")])
        return page

    monkeypatch.setattr(store.client, "scroll", scroll_then_rewrite)
    assert [n async for n in store.encode_missing("docs")] == [1]
    assert await found(store, "docs", "fresh") == ["d1"]
    assert await found(store, "docs", "old") == []


async def test_matches_much_weaker_than_the_best_are_dropped(
    store: QdrantProvider,
) -> None:
    await store.create_collection("docs", 3, lexical=True)
    await store.upsert(
        "docs", [point(n, f"error ERR-{4000 + n} in the gateway") for n in range(1, 30)]
    )
    assert await found(store, "docs", "what is error ERR-4007") == ["d7"]


async def test_the_callers_filter_applies(store: QdrantProvider) -> None:
    from qdrant_client.models import FieldCondition, Filter, MatchValue

    await store.create_collection("docs", 3, lexical=True)
    await store.upsert("docs", [point(1, "gateway"), point(2, "gateway")])
    only = Filter(
        must=[FieldCondition(key="document_id", match=MatchValue(value="d2"))]
    )
    assert await found(store, "docs", "gateway", query_filter=only) == ["d2"]
    assert await found(store, "docs", "gateway", filter=only) == ["d2"]


async def test_an_old_server_or_client_is_named(
    store: QdrantProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.create_collection("docs", 3, lexical=False)
    real = store.client
    info = await real.get_collection("docs")
    refuses = AsyncMock(side_effect=RuntimeError("404 (Not Found)"))
    answers = AsyncMock(return_value=info)
    monkeypatch.setattr(
        store,
        "client",
        SimpleNamespace(get_collection=answers, create_vector_name=refuses),
    )
    with pytest.raises(VectorStoreError, match=r"server 1\.18.*404"):
        await store.enable_lexical("docs")
    monkeypatch.setattr(store, "client", SimpleNamespace(get_collection=answers))
    with pytest.raises(VectorStoreError, match=r"qdrant-client 1\.18"):
        await store.enable_lexical("docs")
    monkeypatch.setattr(store, "client", real)


async def test_a_failed_write_forgets_what_it_knew(store: QdrantProvider) -> None:
    # The collection was dropped and made again without the index elsewhere.
    await store.create_collection("docs", 3, lexical=True)
    await store.client.delete_collection("docs")
    await store.client.create_collection(
        "docs",
        vectors_config=models.VectorParams(size=3, distance=models.Distance.COSINE),
    )
    await store.upsert("docs", POINTS)  # the provider's own retry gets through
    assert len(await store.search("docs", VECTOR, tenant_id="t1")) == 5


async def test_the_encoding_failure_of_a_probe_fails_the_write(
    store: QdrantProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Writing on would leave the point out of the index, silently.
    await store.create_collection("docs", 3, lexical=True)
    store.forget_lexical("docs")
    monkeypatch.setattr(
        store.client, "get_collection", AsyncMock(side_effect=OSError("down"))
    )
    with pytest.raises(VectorStoreError, match="down"):
        await QdrantProvider.upsert.__wrapped__.__wrapped__(store, "docs", POINTS)  # type: ignore[attr-defined]


def test_the_vector_is_named_after_the_encoding() -> None:
    assert LEXICAL_VECTOR == "lexical_v1"
