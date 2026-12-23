"""Hierarchical chunks: what is stored, what a search gives back."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from baselith.core.context import reset_tenant_context, set_tenant_context
from baselith.core.models.domain import Document
from baselith.core.services.vectorstore.chunking import (
    PARENT_FIRST,
    PARENT_ID,
    PARENT_TEXT,
    chunk_point_id,
)
from baselith.core.services.vectorstore.orchestrator import CHUNKS_PER_PASSAGE
from baselith.core.services.vectorstore.parent_chunks import hierarchical_chunks
from baselith.core.services.vectorstore.providers.qdrant_provider import QdrantProvider
from tests.integration.passage_contract import (
    DIM,
    GUIDE,
    WordEmbedder,
    ask,
    check_passages,
    ingest,
    passage_service,
    section,
)

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _tenant() -> Iterator[None]:
    token = set_tenant_context("t1")
    yield
    reset_tenant_context(token)


@pytest.fixture
async def provider() -> AsyncIterator[QdrantProvider]:
    store = QdrantProvider(mode="embedded")
    await store.create_collection("docs", DIM, lexical=False)
    yield store
    await store.client.close()


def _limits(provider: Any, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record the depth of every vector search."""
    seen: list[int] = []
    real = provider.search

    async def search(**kwargs: Any) -> Any:
        seen.append(kwargs["limit"])
        return await real(**kwargs)

    monkeypatch.setattr(provider, "search", search)
    return seen


# --- cutting


def test_a_passage_is_stored_once_and_every_chunk_points_at_it() -> None:
    chunks = hierarchical_chunks("d", GUIDE, "guide.md")
    holders = [i for i, c in enumerate(chunks) if PARENT_TEXT in c]
    assert len(holders) == 3
    assert {c[PARENT_FIRST] for c in chunks} == set(holders)
    for chunk in chunks:
        holder = chunks[chunk[PARENT_FIRST]]
        assert holder[PARENT_ID] == chunk[PARENT_ID]
        assert chunk["text"] in holder[PARENT_TEXT]
        assert len(chunk["text"]) <= 400 and len(holder[PARENT_TEXT]) <= 2000


def test_small_sections_share_a_passage_under_their_common_heading() -> None:
    text = "# Guide\n\nIntro.\n\n## A\n\nOne.\n\n### A1\n\nTwo.\n\n### A2\n\nThree."
    (chunk,) = hierarchical_chunks("d", text, "g.md")
    assert chunk[PARENT_TEXT] == text
    assert chunk["headings"] == ["Guide"]
    (chunk,) = hierarchical_chunks("d", text[text.index("### A1") :], "g.md")
    assert chunk["headings"] == []
    # An equal title further down is not a shared path.
    text = "# G\n\n## A\n\n### Notes\n\nOne.\n\n## B\n\n### Notes\n\nTwo."
    (chunk,) = hierarchical_chunks("d", text, "g.md")
    assert chunk["headings"] == ["G"]


@pytest.mark.parametrize(
    ("name", "unit"),
    [
        ("g.md", "## Long\n\n" + "One sentence of a long paragraph. " * 45),
        ("m.py", "def a():\n" + "    total = compute(total)\n" * 45),
    ],
)
def test_a_unit_that_fits_is_kept_verbatim(name: str, unit: str) -> None:
    chunks = hierarchical_chunks("d", unit, name)
    assert [c[PARENT_TEXT] for c in chunks if PARENT_TEXT in c] == [unit.strip()]


def test_python_units_and_plain_text_are_cut_too() -> None:
    code = "def a():\n    return 1\n\n\ndef b():\n    return 2\n"
    (chunk,) = hierarchical_chunks("d", code, "m.py")
    assert "def a" in chunk[PARENT_TEXT] and "def b" in chunk[PARENT_TEXT]
    prose = "\n\n".join(f"Paragraph {n}. " + "word " * 60 for n in range(20))
    chunks = hierarchical_chunks("d", prose)
    passages = [c[PARENT_TEXT] for c in chunks if PARENT_TEXT in c]
    assert len(passages) > 2 and all(len(p) <= 2000 for p in passages)
    assert all(f"Paragraph {n}." in " ".join(passages) for n in range(20))


def test_a_passage_id_changes_with_document_place_and_text() -> None:
    def ids(doc: str, text: str) -> set[str]:
        return {c[PARENT_ID] for c in hierarchical_chunks(doc, text, "g.md")}

    same_twice = "\n\n".join([section("Same", "Fact.", "Other.")] * 4)
    assert len(ids("d", same_twice)) == 2
    assert ids("d", GUIDE) == ids("d", GUIDE)
    assert not ids("d", GUIDE) & ids("e", GUIDE)
    assert ids("d", GUIDE.replace("hourly", "daily")) != ids("d", GUIDE)


# --- searching


async def test_the_contract_on_the_in_process_engine(provider: QdrantProvider) -> None:
    await check_passages(passage_service(provider, "docs"))


async def test_the_payload_holds_no_extra_copies(provider: QdrantProvider) -> None:
    await ingest(passage_service(provider, "docs"), GUIDE)
    rows, _ = await provider.scroll(collection_name="docs", limit=100)
    for row in rows:
        assert "chunk_body" not in row.payload and "original_text" not in row.payload
    assert sum(PARENT_TEXT in row.payload for row in rows) == 3


async def test_the_search_reads_deeper_only_where_passages_live(
    provider: QdrantProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _limits(provider, monkeypatch)
    service = passage_service(provider, "docs")
    await ingest(service, "plain words here", doc="flat", chunking="default")
    await ask(service, "plain words", top_k=2)
    assert seen == [2]

    await ingest(service, GUIDE)
    seen.clear()
    await ask(passage_service(provider, "docs"), "when do snapshots expire")
    assert seen == [1]
    seen.clear()
    assert len(await ask(service, "storage1 storage2 storage3", top_k=2)) == 2
    assert seen == [2, 2 * CHUNKS_PER_PASSAGE]
    seen.clear()
    await ask(service, "storage1 storage2 storage3", top_k=2)
    assert seen == [2 * CHUNKS_PER_PASSAGE]


async def test_both_kinds_of_document_share_a_collection(
    provider: QdrantProvider,
) -> None:
    service = passage_service(provider, "docs")
    for n in range(2 * CHUNKS_PER_PASSAGE + 1):
        await ingest(service, f"plain fact {n}", doc=f"flat{n}", chunking="default")
    await ingest(service, GUIDE)
    hits = await ask(service, "plain fact snapshots expire", top_k=15)
    assert len(hits) == 15 and hits == sorted(hits, key=lambda h: -h.score)
    kinds = {h.document_id == "guide": len(h.content) > 400 for h in hits}
    assert kinds == {True: True, False: False}
    # The collection is known to hold passages; a flat answer is still cut to size.
    flat = await ask(service, "plain fact", top_k=2)
    assert [h.document_id[:4] for h in flat] == ["flat", "flat"]


async def test_an_entry_keeps_rank_score_and_metadata_of_its_best_chunk(
    provider: QdrantProvider,
) -> None:
    service = passage_service(provider, "docs")
    await ingest(service, GUIDE, metadata={"team": "ops"})
    vector = await WordEmbedder().encode("visitors must sign the register first")
    raw = await provider.search(
        collection_name="docs", query_vector=vector, limit=1, tenant_id="t1"
    )
    (result,) = await service.search(vector, k=1)
    assert result.score == raw[0].score
    assert result.document.id == "guide"
    meta = result.document.metadata
    assert meta["text"] == raw[0].payload["text"] != result.document.content
    assert meta["chunk_index"] == raw[0].payload["chunk_index"]
    assert (meta["team"], meta["headings"]) == ("ops", ["Access"])


async def test_an_unreadable_passage_serves_the_chunk_and_is_not_cached(
    provider: QdrantProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = passage_service(provider, "docs", search_cache_enabled=True)
    cache = SimpleNamespace(get=AsyncMock(return_value=None), set=AsyncMock())
    service.search_cache = service.orchestrator.search_cache = cache
    await ingest(service, GUIDE)
    cache.set.reset_mock()
    vector = await WordEmbedder().encode("visitors sign the register")
    with monkeypatch.context() as patch:
        patch.setattr(provider, "search", _only(provider, "Visitors"))
        patch.setattr(provider, "retrieve", AsyncMock(side_effect=OSError("down")))
        (result,) = await service.search(vector, k=1)
    await service.orchestrator.drain_cache_writes()
    assert result.document.content == result.document.metadata["text"]
    assert not cache.set.called

    (result,) = await service.search(vector, k=1)
    await service.orchestrator.drain_cache_writes()
    assert "Badges open the lab." in result.document.content
    assert cache.set.called


async def test_a_passage_is_read_only_when_it_is_not_among_the_hits(
    provider: QdrantProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = passage_service(provider, "docs")
    await ingest(service, GUIDE)
    read = AsyncMock(side_effect=provider.retrieve)
    monkeypatch.setattr(provider, "retrieve", read)
    vector = await WordEmbedder().encode("storage1 backups run hourly")
    results = await service.search(vector, k=4)
    assert len(results) == 3 and not read.called

    monkeypatch.setattr(provider, "search", _only(provider, "Visitors"))
    (result,) = await service.search(vector, k=1)
    assert "Badges" in result.document.content
    assert read.await_args is not None
    assert read.await_args.kwargs["tenant_id"] == "t1"
    assert len(read.await_args.kwargs["point_ids"]) == 1


async def test_a_passage_of_another_version_is_never_served(
    provider: QdrantProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = passage_service(provider, "docs")
    await ingest(service, GUIDE)
    stale = _only(provider, "Visitors")
    rows = await stale(collection_name="docs", tenant_id="t1")
    await ingest(service, GUIDE.replace("Badges open", "Keys open"))
    monkeypatch.setattr(provider, "search", AsyncMock(return_value=rows))
    (result,) = await service.search([1.0] * DIM, k=1)
    assert "Keys" not in result.document.content
    assert result.document.content == rows[0].payload["text"]


def _only(provider: Any, words: str) -> Any:
    """A search that finds the chunk with ``words`` and not its passage's holder."""

    async def search(**kwargs: Any) -> list[Any]:
        rows, _ = await provider.scroll(
            collection_name="docs", limit=100, tenant_id=kwargs["tenant_id"]
        )
        found = [r for r in rows if words in r.payload["text"]]
        assert found and PARENT_TEXT not in found[0].payload
        return [
            SimpleNamespace(id=r.id, score=0.9, payload=r.payload, vector=None)
            for r in found[:1]
        ]

    return search


async def test_the_reranker_reads_chunks_and_passages_are_merged_after_it(
    provider: QdrantProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = passage_service(provider, "docs")
    await ingest(service, GUIDE)
    seen: list[Any] = []

    async def rerank(query: str, results: list[Any], top_k: int) -> list[Any]:
        seen.extend(results)
        ranked = sorted(results, key=lambda r: "Visitors" not in r.document.content)
        for place, result in enumerate(ranked):
            result.score = 1.0 - place / 100
        return ranked[:top_k]

    monkeypatch.setattr(
        "baselith.core.services.retrieval.reranker.get_reranker",
        lambda: SimpleNamespace(rerank=rerank),
    )
    vector = await WordEmbedder().encode("invoices monday")
    results = await service.search(vector, k=3, query_text="q", rerank=True)
    assert max(len(r.document.content) for r in seen) <= 400
    assert "Visitors" in results[0].document.content and results[0].score == 1.0
    assert "Badges" in results[0].document.content
    assert len({r.document.content for r in results}) == 3

    failing = AsyncMock(side_effect=RuntimeError("no model"))
    monkeypatch.setattr(
        "baselith.core.services.retrieval.reranker.get_reranker",
        lambda: SimpleNamespace(rerank=failing),
    )
    vector = await WordEmbedder().encode("storage1 storage2 storage3 storage4 monday")
    results = await service.search(vector, k=2, query_text="q", rerank=True)
    assert len(results) == 2 and "Backups" in results[0].document.content


# --- choosing the mode


async def test_the_setting_changes_what_default_means(provider: QdrantProvider) -> None:
    on = passage_service(provider, "docs", hierarchical_chunks=True)
    await ingest(on, GUIDE, doc="a", chunking="default")
    rows, _ = await provider.scroll(collection_name="docs", limit=100)
    assert all(PARENT_ID in row.payload for row in rows)
    await ingest(on, GUIDE, doc="b", chunking="auto")
    (auto,) = await on.retrieve([chunk_point_id("b", 0, "t1")])
    assert PARENT_ID not in auto.payload


async def test_a_plain_index_call_never_makes_passages(
    provider: QdrantProvider,
) -> None:
    """Agent memory writes through ``index``; its entries must stay as they are."""
    service = passage_service(provider, "docs", hierarchical_chunks=True)
    await service.index([Document(id="m", content=GUIDE)], embedder=WordEmbedder())
    (row,) = await service.retrieve([chunk_point_id("m", 0, "t1")])
    assert PARENT_ID not in row.payload


async def test_caller_metadata_cannot_forge_a_passage(provider: QdrantProvider) -> None:
    service = passage_service(provider, "docs")
    forged = {PARENT_ID: "x", PARENT_FIRST: 0, PARENT_TEXT: "forged"}
    await ingest(service, "plain words", chunking="default", metadata=forged)
    (hit,) = await ask(service, "plain words")
    assert hit.content == "plain words"


# --- values a caller chose


def _hit(score: float, **meta: Any) -> Any:
    from baselith.core.models.domain import SearchResult

    return SearchResult(
        document=Document(id="d", content="chunk words", metadata=dict(meta)),
        score=score,
    )


@pytest.mark.parametrize("stored", [["a"], {"a": 1}, 7, None, b"p"])
async def test_a_stored_passage_id_that_is_not_text_never_breaks_a_search(
    stored: Any,
) -> None:
    """A point written before indexing checked the id can hold anything."""
    from baselith.core.services.vectorstore.parent_chunks import (
        distinct_passages,
        expand_results,
    )

    passage = {PARENT_ID: "p1", PARENT_FIRST: 0}
    hits = [
        _hit(0.9, **{PARENT_ID: stored, PARENT_FIRST: 0, PARENT_TEXT: "x" * 9000}),
        _hit(0.8, **{PARENT_ID: stored, PARENT_FIRST: 0}),
        _hit(0.7, **passage, **{PARENT_TEXT: "the whole passage"}),
        _hit(0.6, **passage),
    ]
    fetch = AsyncMock(return_value=[])

    assert distinct_passages(hits) == 3
    expanded, complete = await expand_results(hits, 10, tenant_id="t1", fetch=fetch)

    assert [r.document.content for r in expanded] == [
        "chunk words",
        "chunk words",
        "the whole passage",
    ]
    assert [r.score for r in expanded] == [0.9, 0.8, 0.7]
    # Nothing to fetch for a chunk that names no passage, nothing left unread,
    # and the text a caller planted is not handed back as metadata.
    assert complete and not fetch.called
    assert not any(PARENT_TEXT in r.document.metadata for r in expanded)


async def test_a_point_already_stored_with_a_list_id_is_served_as_its_chunk(
    provider: QdrantProvider,
) -> None:
    service = passage_service(provider, "docs")
    await ingest(service, GUIDE)
    vector = await WordEmbedder().encode("poisoned words")
    await provider.upsert(
        collection_name="docs",
        points=[
            {
                "id": chunk_point_id("old", 0, "t1"),
                "vector": vector,
                "payload": {
                    "text": "poisoned words",
                    "document_id": "old",
                    "tenant_id": "t1",
                    "chunk_index": 0,
                    "chunk_count": 1,
                    PARENT_ID: ["not", "text"],
                    PARENT_FIRST: 0,
                    PARENT_TEXT: "planted",
                },
            }
        ],
    )

    first, *rest = await ask(service, "poisoned words", top_k=3)

    assert first.content == "poisoned words"
    assert rest and all("planted" not in hit.content for hit in rest)
    (theirs,) = await ask(service, "when do snapshots expire")
    assert "Backups run hourly." in theirs.content


async def test_precomputed_chunks_cannot_plant_a_passage_that_breaks_search(
    provider: QdrantProvider,
) -> None:
    service = passage_service(provider, "docs")
    planted = [
        {
            "text": "plain words",
            PARENT_ID: ["not", "text"],
            PARENT_FIRST: 0,
            PARENT_TEXT: "x" * 1_000_000,
        },
        {
            "text": "other words",
            PARENT_ID: "p",
            PARENT_FIRST: 1,
            PARENT_TEXT: "y" * 1_000_000,
        },
    ]
    await ingest(
        service, "the text", chunking="default", metadata={"ingestion_chunks": planted}
    )

    rows, _ = await provider.scroll(collection_name="docs", limit=10)
    assert sorted(len(str(row.payload)) for row in rows)[-1] < 2000
    assert [PARENT_ID in row.payload for row in sorted(rows, key=_index)] == [
        False,
        True,
    ]
    (hit,) = await ask(service, "plain words")
    assert hit.content == "plain words"
    (other,) = await ask(service, "other words")
    assert other.content == "other words"


def _index(row: Any) -> int:
    return int(row.payload["chunk_index"])
