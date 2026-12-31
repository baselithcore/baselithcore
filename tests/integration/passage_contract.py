"""What hierarchical chunks must do, whichever store holds them.

Run on Qdrant's in-process engine by the unit suite and on real servers by
``tests/integration/test_passage_search_integration.py``.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

from baselith.core.context import reset_tenant_context, set_tenant_context
from baselith.core.services.vectorstore.knowledge import (
    KnowledgeHit,
    delete_document,
    ingest_document,
    search_by_text,
)
from baselith.core.services.vectorstore.service import VectorStoreService

DIM = 256


class WordEmbedder:
    """Texts sharing words are close: enough to rank, and always the same."""

    async def encode(self, texts: str | Sequence[str], **_: Any) -> Any:
        if isinstance(texts, str):
            return self._vector(texts)
        return [self._vector(text) for text in texts]

    @staticmethod
    def _vector(text: str) -> list[float]:
        vector = [0.0] * DIM
        for word in re.findall(r"\w+", text.lower()):
            vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % DIM] += 1.0
        return vector if any(vector) else [1.0] * DIM


class NoCache:
    async def get(self, key: str) -> None:
        return None

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None: ...

    async def get_many(self, keys: Sequence[str]) -> list[None]:
        return [None for _ in keys]

    async def set_many(self, *args: Any, **kwargs: Any) -> None: ...


def passage_service(provider: Any, collection: str, **config: Any) -> Any:
    settings = {
        "provider": "test",
        "collection_name": collection,
        "search_limit": 10,
        "search_cache_enabled": False,
        "search_cache_ttl": 300,
        "embedding_model": "words",
        "embedding_dim": DIM,
        "embedding_cache_ttl": 60,
    }
    service = VectorStoreService(
        config=SimpleNamespace(**{**settings, **config}), provider=provider
    )
    service.cache = NoCache()  # type: ignore[assignment]
    return service


def section(title: str, *facts: str) -> str:
    """A section of ~1500 characters with each fact in a paragraph of its own."""
    filler = " ".join(f"{title.lower()}{n}" for n in range(70))
    return f"## {title}\n\n" + "\n\n".join(f"{fact} {filler}" for fact in facts)


GUIDE = "\n\n".join(
    [
        section("Billing", "Invoices leave on monday.", "Refunds need a manager."),
        section("Storage", "Backups run hourly.", "Snapshots expire after a week."),
        section("Access", "Badges open the lab.", "Visitors sign the register."),
    ]
)


async def ingest(service: Any, text: str, doc: str = "guide", **kwargs: Any) -> int:
    options = {"chunking": "hierarchical", "source_name": "guide.md", **kwargs}
    result = await ingest_document(
        text, document_id=doc, service=service, embedder=WordEmbedder(), **options
    )
    return result.chunks


async def ask(service: Any, query: str, top_k: int = 1) -> list[KnowledgeHit]:
    return await search_by_text(
        query, top_k=top_k, service=service, embedder=WordEmbedder()
    )


async def check_passages(service: Any) -> None:
    """Expects an empty, existing collection of ``DIM`` dimensions."""
    await ingest(service, GUIDE)

    # One precise match brings back the whole section, both facts included.
    (hit,) = await ask(service, "when do snapshots expire")
    assert "Snapshots expire after a week." in hit.content
    assert "Backups run hourly." in hit.content
    assert "Invoices" not in hit.content
    assert not [key for key in hit.metadata if key.startswith("parent_chunk")]

    # Chunks of one section count once, so there is room for the others.
    hits = await ask(service, "storage1 storage2 storage3 billing1", top_k=3)
    assert len({h.content for h in hits}) == len(hits) == 3

    # Another tenant neither finds the passage nor shares it.
    token = set_tenant_context("t2")
    try:
        assert await ask(service, "when do snapshots expire") == []
        await ingest(service, section("Storage", "Snapshots expire never."))
        (theirs,) = await ask(service, "when do snapshots expire")
        assert "never" in theirs.content and "a week" not in theirs.content
    finally:
        reset_tenant_context(token)
    (ours,) = await ask(service, "when do snapshots expire")
    assert "a week" in ours.content

    # A shorter version leaves nothing of the longer one behind.
    await ingest(service, section("Storage", "Snapshots expire after a day."))
    hits = await ask(service, "visitors sign the register invoices", top_k=10)
    assert [h.content.count("a day") for h in hits] == [1]

    await delete_document("guide", service=service)
    assert await ask(service, "snapshots", top_k=10) == []
