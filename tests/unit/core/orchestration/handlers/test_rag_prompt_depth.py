"""How many retrieved chunks reach the model, with and without re-ranking."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.orchestration.handlers.rag import StandardRagHandler
from baselith.core.orchestration.handlers.rag_stream import StandardRagStreamHandler


class _Embedder:
    async def encode(self, query: str) -> list[float]:
        return [0.1, 0.2]


class _Store:
    """A store that returns ``pool`` hits whatever ``k`` says (worst case)."""

    def __init__(self, pool: int = 20) -> None:
        self.pool = pool
        self.calls: list[dict[str, Any]] = []

    async def search(self, **kwargs: Any) -> list[Any]:
        self.calls.append(kwargs)
        return [
            SimpleNamespace(
                document=SimpleNamespace(
                    id=f"d{i}", content=f"chunk {i}", metadata={"source": f"s{i}"}
                ),
                score=1.0 - i / 100,
            )
            for i in range(self.pool)
        ]


class _LLM:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def generate_response(self, prompt: str, **kwargs: Any) -> str:
        self.prompts.append(prompt)
        return "answer"

    async def generate_response_stream(
        self, prompt: str, **kwargs: Any
    ) -> AsyncIterator[str]:
        self.prompts.append(prompt)
        yield "answer"


def _config(*, rerank: bool) -> Any:
    return SimpleNamespace(
        enable_reranking=rerank,
        final_top_k=3,
        initial_search_k=20,
        embedder_model="m",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("rerank", [False, True])
@pytest.mark.parametrize("streaming", [False, True])
async def test_at_most_final_top_k_chunks_reach_the_prompt(
    rerank: bool, streaming: bool
) -> None:
    store, llm = _Store(), _LLM()
    kwargs: dict[str, Any] = dict(
        vector_store=store,
        llm_service=llm,
        config=_config(rerank=rerank),
        embedder=_Embedder(),
    )
    context: dict[str, Any] = {}
    if streaming:
        _ = [c async for c in StandardRagStreamHandler(**kwargs).handle("q", context)]
    else:
        await StandardRagHandler(**kwargs).handle("q", context)

    assert store.calls[0]["k"] == 3
    assert store.calls[0]["rerank"] is rerank
    prompt = llm.prompts[0]
    assert prompt.count("Source [") == 3
    assert "Source [d2]" in prompt and "Source [d3]" not in prompt


@pytest.mark.asyncio
async def test_the_best_ranked_chunks_are_the_ones_kept() -> None:
    store, llm = _Store(), _LLM()
    handler = StandardRagHandler(
        vector_store=store,
        llm_service=llm,
        config=_config(rerank=False),
        embedder=_Embedder(),
    )

    results, _, sources = await handler.retrieve("q", {})

    assert [r.document.id for r in results] == ["d0", "d1", "d2"]
    assert [s["source"] for s in sources] == ["s0", "s1", "s2"]
    assert [s["document_id"] for s in sources] == ["d0", "d1", "d2"]
