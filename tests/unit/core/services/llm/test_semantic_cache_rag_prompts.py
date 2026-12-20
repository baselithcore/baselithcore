"""The semantic cache must not answer one RAG question with another's answer.

The text path handed the whole assembled prompt — history, retrieved chunks,
question — to the semantic cache. Two different questions over the same
chunks are then near-identical text: the word n-gram tier matched them above
its 0.8 Jaccard threshold, the embedding tier measured 0.97, and the second
question got the first one's answer. A prompt that embeds retrieved or
external content (the untrusted-content envelope) now skips the semantic
cache entirely; the exact response cache, keyed on the whole prompt, still
serves a verbatim repeat.
"""

from unittest.mock import AsyncMock, MagicMock, Mock, patch

import numpy as np
import pytest

from baselith.core.cache.fingerprint import jaccard, ngram_fingerprint
from baselith.core.cache.semantic_cache import SemanticLLMCache
from baselith.core.orchestration.tool_output import wrap_untrusted
from baselith.core.services.llm import LLMService
from baselith.core.services.llm._semantic_scope import carries_external_content

pytestmark = pytest.mark.unit

CHUNKS = "\n\n".join(
    f"Source [doc-{i}]:\n"
    + wrap_untrusted(
        f"Section {i} of the employee handbook. Holidays accrue monthly at a "
        f"rate set by contract grade {i}; unused days roll over once, and the "
        f"approval chain runs through the line manager and then HR.",
        source="document_retrieval",
    )
    for i in range(8)
)


def _rag_prompt(question: str) -> str:
    """The shape of the RAG handler's user prompt."""
    return f"Context:\n{CHUNKS}\n\nQuestion: {question}\n\nAnswer:"


Q1 = "How many holiday days roll over?"
Q2 = "Who approves a holiday request?"


@pytest.fixture
def semantic_cache():
    # Every text embeds to the same vector: the embedding tier would match ANY
    # two prompts, so only the bypass can keep the answers apart.
    with patch("baselith.core.nlp.models.get_embedder") as mock_get:
        embedder = MagicMock()
        embedder.encode.return_value = np.array([1.0, 0.0, 0.0])
        mock_get.return_value = embedder
        yield SemanticLLMCache(maxsize=10, ttl=60, threshold=0.8)


@pytest.fixture
def service(semantic_cache):
    with patch("baselith.core.services.llm.service.get_llm_config") as config:
        config.return_value = Mock(
            provider="ollama",
            model="llama3.2",
            api_base=None,
            enable_cache=False,
            cache_max_size=1000,
            cache_ttl=3600,
            thinking_enabled=False,
            max_tokens=None,
        )
        svc = LLMService()
    svc.cache = None
    svc.semantic_cache = semantic_cache
    provider = Mock()
    provider.generate = AsyncMock(side_effect=[("answer-1", 5), ("answer-2", 5)])
    svc.provider = provider
    svc._provider_chain = [provider]
    return svc


def test_the_two_prompts_would_collide_on_the_fingerprint_tier():
    """Precondition: without the bypass the n-gram tier alone serves Q2."""
    score = jaccard(
        ngram_fingerprint(_rag_prompt(Q1)), ngram_fingerprint(_rag_prompt(Q2))
    )
    assert score >= 0.8


def test_an_enveloped_prompt_is_detected():
    assert carries_external_content(_rag_prompt(Q1))
    assert not carries_external_content("What is Python?")


async def test_two_questions_over_the_same_context_get_their_own_answers(service):
    first = await service.generate_response(_rag_prompt(Q1))
    second = await service.generate_response(_rag_prompt(Q2))

    assert (first, second) == ("answer-1", "answer-2")
    assert service.provider.generate.await_count == 2


async def test_a_rag_answer_is_never_stored_for_similarity_lookups(
    service, semantic_cache
):
    await service.generate_response(_rag_prompt(Q1))

    # A later plain prompt (any prompt matches by embedding here) finds nothing.
    assert len(semantic_cache) == 0
    assert await semantic_cache.get_similar(Q1) is None


async def test_plain_prompts_still_use_the_semantic_cache(service):
    assert await service.generate_response("Greet me") == "answer-1"
    assert await service.generate_response("Greet me!") == "answer-1"
    assert service.provider.generate.await_count == 1
