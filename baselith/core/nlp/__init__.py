"""
Core NLP Module.

Provides embedder and reranker utilities with caching support.
Consolidated entry point that re-exports from models.py.

The package surface is what ``__all__`` lists: the embedder and reranker
factories and their lazy and cached wrappers, the query-side and document-side
helpers (:func:`aencode_query`, :func:`model_prompt`, :func:`cache_key`, the
``QUERY`` and ``DOCUMENT`` roles), :func:`score_pairs` for reranking and the
spaCy helpers. ``baselith.core.nlp._remote`` (the remote stand-ins) is private
and carries no promise, and :func:`get_pipeline` is a thin convenience over
``transformers.pipeline`` that is deliberately left out of ``__all__``.
"""

from __future__ import annotations

from functools import cache, lru_cache
from typing import Any

from baselith.core.nlp.lazy import (
    LazyEmbedder,
    LazyReranker,
    aget_embedder,
    aget_reranker,
)
from baselith.core.nlp.models import (
    CachedEmbedder,
    get_embedder,
    get_reranker,
)
from baselith.core.nlp.rerank import score_pairs
from baselith.core.nlp.roles import (
    DOCUMENT,
    QUERY,
    aencode_query,
    cache_key,
    model_prompt,
)
from baselith.core.nlp.spacy_utils import extract_spacy_metadata, is_spacy_available
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)


@cache
def get_pipeline(task: str, model_name: str | None = None, **kwargs: Any) -> Any:
    """
    Get a HuggingFace pipeline for various NLP tasks.

    Args:
        task: One of "summarization", "translation", "sentiment-analysis",
              "text-generation", "question-answering", "zero-shot-classification"
        model_name: Optional specific model, uses task default otherwise
        **kwargs: Additional arguments passed to pipeline()

    Returns:
        HuggingFace Pipeline instance
    """
    from transformers import pipeline

    return pipeline(task, model=model_name, **kwargs)  # type: ignore[call-overload]


__all__ = [
    "DOCUMENT",
    "QUERY",
    "CachedEmbedder",
    "LazyEmbedder",
    "LazyReranker",
    "aencode_query",
    "aget_embedder",
    "aget_reranker",
    "cache_key",
    "extract_spacy_metadata",
    "get_embedder",
    "get_reranker",
    "is_spacy_available",
    "model_prompt",
    "score_pairs",
]
