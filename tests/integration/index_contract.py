"""What an index must hold after a run, checked against a real store.

Shared by the unit suite (embedded Qdrant) and the integration suite (a Qdrant
server and pgvector). Sources are real folders; the embedder is a word hash.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from baselith.core.context import reset_tenant_context, set_tenant_context
from baselith.core.models.domain import Document
from baselith.core.services.indexing.service import IndexingService
from baselith.core.services.indexing.state import IndexingStats
from baselith.plugins.document_sources.sources.filesystem import (
    FilesystemDocumentSource,
)
from baselith.plugins.document_sources.sources.labels import build_name_label
from tests.integration.passage_contract import DIM, WordEmbedder, passage_service


@contextmanager
def tenant(name: str) -> Iterator[None]:
    """Bind a tenant for a block."""
    token = set_tenant_context(name)
    try:
        yield
    finally:
        reset_tenant_context(token)


class FakeRedis:
    """The three commands the registry uses."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(self, key: str, value: str) -> None:
        self.data[key] = value

    async def delete(self, *keys: str) -> int:
        return sum(self.data.pop(key, None) is not None for key in keys)


class Deployment:
    """One folder of documents, one store and one Redis, across restarts."""

    def __init__(self, provider: Any, collection: str, root: Path) -> None:
        self.provider = provider
        self.collection = collection
        self.root = root
        self.redis = FakeRedis()
        root.mkdir(parents=True, exist_ok=True)

    def write(self, name: str, text: str) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def source(self) -> FilesystemDocumentSource:
        return FilesystemDocumentSource(self.root, extensions=(".md", ".markdown"))

    def store(self, **config: Any) -> Any:
        return passage_service(
            self.provider, config.pop("collection", self.collection), **config
        )

    async def run(self, sources: Any = None, **config: Any) -> IndexingStats:
        """An incremental run by a new process with these settings."""
        store = self.store(**config)
        settings = {
            "index_batch_size": 4,
            "index_max_concurrency": 2,
            "hierarchical_chunks": False,
        }
        service = IndexingService(
            vectorstore_service=store,
            embedder=WordEmbedder(),
            config=SimpleNamespace(
                **{**vars(store.config), **settings, **config},
            ),
        )
        service._store._redis = self.redis
        return await service.index_documents(sources=sources or [self.source()])

    async def store_document(self, uid: str, text: str, **metadata: Any) -> None:
        """Put a document in the store without the indexing service."""
        store = self.store()
        document = Document(id=uid, content=text, metadata=metadata)
        assert await store.index([document], embedder=WordEmbedder()) == 1

    async def store_as_before(self, name: str, text: str) -> str:
        """Store a file the way earlier releases did: an id from its name alone."""
        uid = build_name_label(Path(name))
        await self.store_document(
            uid,
            text,
            origin="filesystem",
            relative_path=name,
            filename=Path(name).name,
        )
        return uid

    async def drop_collection(self) -> None:
        """What an operator does to clear the index."""
        if hasattr(self.provider, "client"):
            await self.provider.client.delete_collection(self.collection)
            return
        from baselith.core.db.connection import get_async_cursor

        async with get_async_cursor() as cur:
            await cur.execute(f"DROP TABLE vs_{self.collection}")

    async def texts(self, collection: str | None = None) -> list[str]:
        """Text of every stored chunk of the current tenant."""
        points, _ = await self.store().scroll(collection or self.collection, limit=500)
        return sorted(point.payload["text"] for point in points)


def counts(stats: IndexingStats) -> tuple[int, int, int]:
    """``(new, skipped, deleted)``."""
    return stats.new_documents, stats.skipped_documents, stats.deleted_documents


async def check_settings(app: Deployment) -> None:
    """Whatever decides the vectors, when changed, rewrites the documents."""
    app.write("refund.md", "Refunds take thirty days.")
    app.write("ship.md", "Shipping takes two days.")
    assert counts(await app.run()) == (2, 0, 0)  # creates the collection too
    assert counts(await app.run()) == (0, 2, 0)
    assert counts(await app.run(embedding_model="other")) == (2, 0, 0)
    assert counts(await app.run(embedding_model="other")) == (0, 2, 0)
    both = {"embedding_model": "other", "hierarchical_chunks": True}
    assert counts(await app.run(**both)) == (2, 0, 0)
    assert len(await app.texts()) == 2


async def check_tenants(app: Deployment) -> None:
    """Each tenant has its own copy, and its own removals."""
    first = app.write("a.md", "About refunds.")
    assert counts(await app.run()) == (1, 0, 0)
    with tenant("acme"):
        assert counts(await app.run()) == (1, 0, 0)
    first.unlink()
    app.write("b.md", "About shipping.")
    with tenant("acme"):
        assert counts(await app.run()) == (1, 0, 1)
        assert await app.texts() == ["About shipping."]
    assert await app.texts() == ["About refunds."]
    assert counts(await app.run()) == (1, 0, 1)
    assert await app.texts() == ["About shipping."]


async def check_upgrade_from_name_ids(app: Deployment) -> None:
    """Documents stored under the old ids are replaced, and nothing else is."""
    await app.store().create_collection()
    app.redis.data["baselith:indexing:state"] = "{}"
    app.write("hr/readme.md", "Holidays are twenty five days.")
    app.write("it/readme.md", "Reset the password in the portal.")
    await app.store_as_before("it/readme.md", "Reset the password in the portal.")
    await app.store_as_before("removed.md", "A file deleted before the upgrade.")
    await app.store_document("api-doc", "Sent by a client.", origin="filesystem")
    with tenant("acme"):
        await app.store_as_before("it/readme.md", "The copy of another tenant.")

    assert counts(await app.run()) == (2, 0, 2)
    assert await app.texts() == [
        "Holidays are twenty five days.",
        "Reset the password in the portal.",
        "Sent by a client.",
    ]
    assert counts(await app.run()) == (0, 2, 0)
    assert "baselith:indexing:state" not in app.redis.data
    with tenant("acme"):
        assert await app.texts() == ["The copy of another tenant."]


async def check_partial_upgrade(app: Deployment) -> None:
    """A source read in part still replaces what it did read."""
    await app.store().create_collection()
    app.write("read.md", "New text of a readable file.")
    await app.store_as_before("read.md", "Old text of a readable file.")
    await app.store_as_before("away/gone.md", "On a volume that is not mounted.")

    source = app.source()
    walk = source._iter_files_sync

    def partial() -> Iterator[Path]:
        source.listing.mark_incomplete("cannot list away")
        yield from walk()

    source._iter_files_sync = partial  # type: ignore[method-assign]
    stats = await app.run([source])
    assert counts(stats) == (1, 0, 1)
    assert stats.kept_documents == 1
    assert await app.texts() == [
        "New text of a readable file.",
        "On a volume that is not mounted.",
    ]


async def check_unreadable_source(app: Deployment) -> None:
    """No folder, or an empty one, removes nothing; a deleted file is removed."""
    for number in range(3):
        app.write(f"d{number}.md", f"Document number {number}.")
    assert counts(await app.run()) == (3, 0, 0)
    everything = await app.texts()

    away = app.root.with_name("away")
    app.root.rename(away)
    missing = await app.run()
    assert counts(missing) == (0, 0, 0) and missing.kept_documents == 3
    assert "cannot list" in str(missing.problem())
    app.root.mkdir()  # the mount point without its volume
    empty = await app.run()
    assert counts(empty) == (0, 0, 0) and empty.kept_documents == 3
    assert "listed no documents" in str(empty.problem())
    assert await app.texts() == everything

    app.root.rmdir()
    away.rename(app.root)
    (app.root / "d1.md").unlink()
    back = await app.run()
    assert counts(back) == (0, 2, 1) and back.problem() is None
    assert await app.texts() == ["Document number 0.", "Document number 2."]


async def check_cleared_on_purpose(app: Deployment) -> None:
    """A dropped collection is filled again from what the sources hold now."""
    path = app.write("a.md", "About refunds.")
    await app.run()
    await app.drop_collection()
    assert counts(await app.run()) == (1, 0, 0)
    path.unlink()
    await app.drop_collection()
    await app.run()
    assert await app.texts() == []


CHECKS = [
    check_settings,
    check_tenants,
    check_upgrade_from_name_ids,
    check_partial_upgrade,
    check_unreadable_source,
    check_cleared_on_purpose,
]

__all__ = ["CHECKS", "DIM", "Deployment", "counts", "tenant"]
