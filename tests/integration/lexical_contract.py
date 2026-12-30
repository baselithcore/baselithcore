"""What a keyword index must do, whichever store holds it.

Run on Qdrant's in-process engine by the unit suite and on real servers by
``tests/integration/test_hybrid_search_integration.py``.
"""

from __future__ import annotations

import uuid
from typing import Any

from baselith.core.services.vectorstore._lexical_store import LexicalStore


def point(n: int, text: str, tenant: str = "t1", **payload: Any) -> dict[str, Any]:
    return {
        "id": str(uuid.UUID(int=n)),
        "vector": [1.0, n / 10, 0.0],
        "payload": {
            "tenant_id": tenant,
            "document_id": f"d{n}",
            "text": text,
            **payload,
        },
    }


POINTS = [
    point(1, "the gateway starts in the morning"),
    point(2, "error ERR-4417 raised by the gateway"),
    point(3, "the invoice was sent"),
    point(4, "nothing", title="Renewing a certificate"),
    point(5, "error ERR-4417 of another tenant", tenant="t2"),
    point(6, "?!"),
]

VECTOR = [1.0, 0.0, 0.0]


async def found(
    store: Any, name: str, text: str, tenant: str = "t1", **kwargs: Any
) -> list[str]:
    hits = await store.lexical_search(
        name, VECTOR, text, kwargs.pop("limit", 10), tenant_id=tenant, **kwargs
    )
    return [hit.payload["document_id"] for hit in hits]


async def check_search(store: Any, name: str) -> None:
    """Expects ``POINTS`` stored and indexed."""
    assert await found(store, name, "what is ERR-4417?") == ["d2"]
    assert await found(store, name, "CERTIFICATE renewal") == ["d4"]
    assert await found(store, name, "ERR-4417", tenant="t2") == ["d5"]
    assert await found(store, name, "ERR-4417", tenant="t3") == []
    # Another tenant's better match does not use up the limit.
    assert await found(store, name, "ERR-4417", limit=1) == ["d2"]
    assert await found(store, name, "ERR-4417", tenant="t2", limit=1) == ["d5"]
    assert await found(store, name, "zebra") == []
    assert await found(store, name, "?!") == []
    assert len(await found(store, name, "gateway", limit=1)) == 1
    # The score is the one a vector search gives the same point.
    by_vector = {
        str(hit.id): hit.score
        for hit in await store.search(name, VECTOR, limit=10, tenant_id="t1")
    }
    [hit] = await store.lexical_search(name, VECTOR, "invoice", 10, tenant_id="t1")
    assert abs(hit.score - by_vector[str(hit.id)]) < 1e-4
    assert await found(store, name, "invoice", score_threshold=hit.score - 0.01)
    assert not await found(store, name, "invoice", score_threshold=hit.score + 0.01)


async def check_writes(store: Any, name: str) -> None:
    """Expects ``POINTS`` stored and indexed; changes them."""
    await store.upsert(name, [point(3, "the parcel was sent")])
    assert await found(store, name, "invoice") == []
    assert await found(store, name, "parcel") == ["d3"]
    await store.delete(name, [POINTS[1]["id"]])
    await store.delete_by_filter(name, "document_id", "d3", tenant_id="t1")
    assert await found(store, name, "ERR-4417") == []
    assert await found(store, name, "parcel") == []
    assert await store.lexical_coverage(name) == (len(POINTS) - 2, 0)


async def check_upgrade(store: LexicalStore, name: str) -> None:
    """Expects ``POINTS`` stored in a collection without a keyword index."""
    assert not await store.lexical_ready(name)
    assert await store.lexical_coverage(name) == (len(POINTS), len(POINTS))
    await store.enable_lexical(name)
    assert await store.lexical_ready(name)
    assert await found(store, name, "ERR-4417") == []
    assert await store.lexical_coverage(name) == (len(POINTS), len(POINTS))
    assert [n async for n in store.encode_missing(name, batch_size=4)] == [4, 2]
    assert [n async for n in store.encode_missing(name)] == []
    await store.enable_lexical(name)
    assert await store.lexical_coverage(name) == (len(POINTS), 0)
    await check_search(store, name)
