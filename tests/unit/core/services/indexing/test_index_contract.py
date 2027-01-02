"""What a run leaves in the index, on the in-process Qdrant engine."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.services.indexing._reconcile import index_signature
from baselith.core.services.vectorstore.providers.qdrant_provider import QdrantProvider
from tests.integration.index_contract import CHECKS, Deployment, counts
from tests.integration.passage_contract import WordEmbedder


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Deployment]:
    provider = QdrantProvider(mode="embedded")
    yield Deployment(provider, "docs", tmp_path / "documents")
    await provider.client.close()


@pytest.mark.parametrize("check", CHECKS, ids=lambda check: check.__name__)
async def test_index_contract(app: Deployment, check: Any) -> None:
    await check(app)


async def test_a_new_collection_is_filled(app: Deployment) -> None:
    app.write("a.md", "About refunds.")
    await app.run()
    assert counts(await app.run(collection="docs_v2")) == (1, 0, 0)
    assert await app.texts("docs_v2") == ["About refunds."]
    # Removals go to the collection the run writes to.
    (app.root / "a.md").unlink()
    app.write("b.md", "About shipping.")
    assert counts(await app.run(collection="docs_v2")) == (1, 0, 1)
    assert await app.texts("docs_v2") == ["About shipping."]
    assert await app.texts() == ["About refunds."]


async def test_every_file_is_a_document(app: Deployment) -> None:
    for name in ("hr/readme.md", "it/readme.md", "readme.md", "readme.markdown"):
        app.write(name, f"Text of {name}.")
    assert counts(await app.run()) == (4, 0, 0)
    assert len(await app.texts()) == 4
    assert counts(await app.run()) == (0, 4, 0)


async def test_an_unreadable_file_keeps_its_indexed_version(
    app: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.write("a.md", "About refunds.")
    app.write("b.md", "About shipping.")
    await app.run()
    from baselith.plugins.document_sources import readers

    read = readers.read_markdown
    monkeypatch.setattr(
        readers, "read_markdown", lambda p: None if p.name == "a.md" else read(p)
    )
    stats = await app.run()
    assert counts(stats) == (0, 1, 0) and stats.kept_documents == 1
    assert "could not be read" in str(stats.problem())
    assert len(await app.texts()) == 2


async def test_a_source_that_is_no_longer_active_removes_nothing(
    app: Deployment,
) -> None:
    app.write("a.md", "About refunds.")
    await app.run()

    class Other:
        def iter_items(self) -> list[Any]:
            return [
                SimpleNamespace(uid="x", content="Text.", fingerprint="1", metadata={})
            ]

    stats = await app.run([Other()])
    assert counts(stats) == (1, 0, 0) and stats.kept_documents == 1
    assert len(await app.texts()) == 2


async def test_a_second_document_with_the_same_id_is_reported_not_written(
    app: Deployment, caplog: pytest.LogCaptureFixture
) -> None:
    class Twice:
        def iter_items(self) -> list[Any]:
            return [
                SimpleNamespace(uid="x", content=text, fingerprint=text, metadata={})
                for text in ("first", "second")
            ]

    with caplog.at_level(logging.WARNING):
        assert counts(await app.run([Twice()])) == (1, 0, 0)
    assert "listed twice" in caplog.text
    assert await app.texts() == ["first"]
    assert counts(await app.run([Twice()])) == (0, 1, 0)


async def test_a_document_the_store_refuses_is_reported_and_retried(
    app: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.write("a.md", "About refunds.")

    async def refuse(*_: Any, **__: Any) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(app.provider, "upsert", refuse)
        stats = await app.run()
    assert stats.failed_documents == 1
    assert "1 documents could not be written" in str(stats.problem())
    assert counts(await app.run()) == (1, 0, 0)


async def test_a_document_that_cannot_be_built_is_reported(
    app: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any) -> None:
        raise ValueError("malformed metadata")

    monkeypatch.setattr(
        "baselith.core.services.indexing.service.build_document", broken
    )
    app.write("a.md", "About refunds.")
    stats = await app.run()
    assert stats.failed_documents == 1
    assert "1 documents could not be written" in str(stats.problem())


async def test_the_old_copy_stays_until_the_new_one_is_written(
    app: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    await app.store().create_collection()
    app.write("a.md", "About refunds.")
    await app.store_as_before("a.md", "About refunds.")

    async def refuse(*_: Any, **__: Any) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(app.provider, "upsert", refuse)
        assert counts(await app.run()) == (0, 0, 0)
    assert await app.texts() == ["About refunds."]
    assert counts(await app.run()) == (1, 0, 1)
    assert await app.texts() == ["About refunds."]


async def test_a_single_file_gets_the_id_a_full_run_gives_it(
    app: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    from baselith.core.services.indexing.service import IndexingService

    path = app.write("hr/readme.md", "Holidays are twenty five days.")
    await app.run()
    store = app.store()
    service = IndexingService(
        vectorstore_service=store, embedder=WordEmbedder(), config=store.config
    )
    monkeypatch.setattr(
        service, "_proc_config", SimpleNamespace(documents_root=str(app.root))
    )
    for given in (str(path), "hr/readme.md"):
        assert (await service.ingest_file(given)).new_documents == 1
    assert len(await app.texts()) == 1


async def test_the_rewrite_after_an_upgrade_is_announced_once(
    app: Deployment, caplog: pytest.LogCaptureFixture
) -> None:
    await app.store().create_collection()
    app.write("a.md", "About refunds.")
    await app.store_as_before("a.md", "About refunds.")
    with caplog.at_level(logging.WARNING):
        await app.run()
        await app.run()
    assert caplog.text.count("embedded and written again") == 1
    assert "replacing 1 already stored" in caplog.text


def test_an_install_that_has_no_documents_reports_no_problem() -> None:
    from baselith.core.services.indexing.state import IndexingStats

    stats = IndexingStats(incomplete_sources={"filesystem": "cannot list documents"})
    assert stats.problem() is None


def test_the_signature_follows_every_setting_that_shapes_a_vector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from baselith.core.config.inference import get_embedding_config
    from baselith.core.services.vectorstore import chunking

    def signature(**config: Any) -> str:
        settings = {"embedding_model": "m", "embedding_dim": 8, **config}
        return index_signature(SimpleNamespace(**settings))

    base = signature()
    assert signature() == base
    assert signature(search_limit=3) == base
    seen = {
        base,
        signature(embedding_model="n"),
        signature(embedding_dim=16),
        signature(hierarchical_chunks=True),
    }
    with monkeypatch.context() as changed:
        changed.setattr(chunking, "DEFAULT_CHUNK_SIZE", 500)
        seen.add(signature())
    monkeypatch.setattr(get_embedding_config(), "document_prefix", "passage: ")
    seen.add(signature())
    assert len(seen) == 6
