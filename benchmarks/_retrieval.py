"""In-memory retrieval so ``/v1/chat`` can run without Qdrant or a model download.

A chat turn reaches three things that need infrastructure: an embedding model
(``sentence-transformers``: torch and a ~1 GiB download), a cross-encoder, and
a vector store. None of them is the framework; all of them are *behind a seam
the code itself documents*, so the harness swaps exactly those and leaves the
rest real - the route, the middleware, the orchestrator, the RAG handler, the
caches (``CachedEmbedder`` still writes through the Redis stand-in) and the
OpenAI provider path to :mod:`benchmarks.fake_llm`:

* ``baselith.core.nlp.models._model_classes`` -> deterministic fake
  ``SentenceTransformer`` / ``CrossEncoder`` classes;
* ``VectorStoreService.search`` -> a fixed set of ``--chunks`` documents of
  ``--chunk-chars`` characters (the prompt size is therefore deterministic).

This is a stand-in, said out loud: a number from here says what the *framework*
costs around retrieval and generation, not what Qdrant or an embedding model do.
"""

from __future__ import annotations

import hashlib
from typing import Any

import numpy as np

DIM = 1024
CHUNKS = 5
CHUNK_CHARS = 1000
_PARAGRAPH = (
    "Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod "
    "tempor incididunt ut labore et dolore magna aliqua. "
)


class Source(dict[str, str]):
    """A source reference that can be put in a ``set``.

    The stock RAG handler de-duplicates ``metadata["source"]`` with ``set()``
    while ``ChatResponse.sources`` is a list of mappings, so the reference has to
    be both.
    """

    def __hash__(self) -> int:  # type: ignore[override]
        return hash(tuple(sorted(self.items())))


class FakeSentenceTransformer:
    """Deterministic embeddings: the same text always maps to the same vector."""

    def __init__(self, model_name: str = "bench-embedder", **_: Any) -> None:
        self.model_name = model_name

    def get_sentence_embedding_dimension(self) -> int:
        return DIM

    def encode(self, sentences: str | list[str], **_: Any) -> np.ndarray:
        texts = [sentences] if isinstance(sentences, str) else list(sentences)
        rows = []
        for text in texts:
            seed = int.from_bytes(
                hashlib.blake2b(text.encode(), digest_size=8).digest(), "big"
            )
            rows.append(
                np.random.default_rng(seed).standard_normal(DIM, dtype=np.float32)
            )
        return np.stack(rows) if rows else np.zeros((0, DIM), dtype=np.float32)


class FakeCrossEncoder:
    """Scores a (query, passage) pair by passage position; cheap and stable."""

    def __init__(self, model_name: str = "bench-reranker", **_: Any) -> None:
        self.model_name = model_name

    def predict(self, pairs: Any, **_: Any) -> np.ndarray:
        n = len(pairs)
        return np.linspace(1.0, 0.1, num=n, dtype=np.float32) if n else np.zeros(0)


def results(chunks: int = CHUNKS, chunk_chars: int = CHUNK_CHARS) -> list[Any]:
    """``chunks`` retrieval hits, each ``chunk_chars`` characters long."""
    from baselith.core.models.domain import Document, SearchResult

    body = (_PARAGRAPH * (chunk_chars // len(_PARAGRAPH) + 1))[:chunk_chars]
    return [
        SearchResult(
            document=Document(
                id=f"doc-{i}",
                content=body,
                metadata={
                    "source": Source(document_id=f"doc-{i}", path=f"bench/doc-{i}.md")
                },
            ),
            score=0.9 - i * 0.05,
        )
        for i in range(chunks)
    ]


def install(chunks: int = CHUNKS, chunk_chars: int = CHUNK_CHARS) -> None:
    """Swap the embedding models and the vector search for in-memory ones."""
    from baselith.core.nlp import models
    from baselith.core.services.vectorstore.service import VectorStoreService

    models._model_classes = lambda: (FakeSentenceTransformer, FakeCrossEncoder)  # type: ignore[assignment]
    hits = results(chunks, chunk_chars)

    async def search(self: Any, *args: Any, **kwargs: Any) -> list[Any]:
        return list(hits)

    VectorStoreService.search = search  # type: ignore[method-assign,assignment]
