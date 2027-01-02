"""
NLP Models

Provides embedder and reranker model loading with caching.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, cast

from baselith.core.observability.genai_semconv import provider_attributes
from baselith.core.observability.logging import get_logger
from baselith.core.observability.metrics import (
    GEN_AI_OPERATION_DURATION,
    GEN_AI_TOKEN_USAGE,
)

if TYPE_CHECKING:
    import numpy as np
    from sentence_transformers import (  # type: ignore[import-untyped]
        CrossEncoder,
        SentenceTransformer,
    )

    from baselith.core.services.inference._metering import MeteredEmbedding

from baselith.core.cache import RedisTTLCache, TTLCache, create_redis_client
from baselith.core.cache.redis_vector import RedisVectorCache
from baselith.core.cache.single_flight import LayeredSingleFlight, build_single_flight
from baselith.core.config import (
    get_chat_config,
    get_storage_config,
    get_vectorstore_config,
)
from baselith.core.nlp import _remote  # TEI-backed stand-ins when BASELITH_*_URL is set
from baselith.core.nlp._hosted import (
    HOSTED_EMBEDDING_SYSTEM,
    inference,
    new_metered_embedding,
    record_hosted_usage,
)
from baselith.core.nlp._model_meta import (
    _count_tokens_sync,
    _model_name,
    supports_batch,
)
from baselith.core.nlp._named_cache import NamedModelCache
from baselith.core.nlp.roles import (
    DOCUMENT,
    QUERY,
    cache_key,
    model_encoder,
    model_prompt,
)
from baselith.core.utils.concurrency import run_inference

logger = get_logger(__name__)

#: OTel Gen AI ``gen_ai.operation.name`` for an embedding call. Embeddings are
#: a first-class Gen AI operation in the semantic conventions, and a retrieval
#: trace without them is missing the inference that produced the query vector.
EMBEDDING_OPERATION = "embeddings"

#: ``gen_ai.provider.name`` (custom value) for the local sentence-transformers
#: runtime.
EMBEDDING_SYSTEM = "sentence_transformers"


def _token_usage_enabled() -> bool:
    """Whether embedding spans should carry ``gen_ai.usage.input_tokens``."""
    try:
        return bool(get_vectorstore_config().embedding_token_usage_enabled)
    except Exception as exc:  # config must never break an embedding
        # `exc` is a config-lookup failure, not a credential; the rule matches
        # on "token" (NLP tokenization here, not an auth token).
        # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure
        logger.debug("[embedder] token-usage setting unavailable: %s", exc)
        return False


async def _count_input_tokens(model: Any, texts: list[str]) -> int | None:
    """Token count for *texts*, or ``None`` when it is off or unavailable.

    A real ``gen_ai.usage.input_tokens`` is the only way to compare the cost of
    an embedding with the rest of the Gen AI calls, but obtaining it means
    tokenizing the text a second time — a full, CPU-bound pass. So it is
    gated on ``VECTORSTORE_EMBEDDING_TOKEN_USAGE_ENABLED`` (off by default),
    counts only the texts that actually reached the model (a cache hit pays
    nothing), and runs on the shared inference pool so it never blocks the
    event loop.
    """
    if not texts or not _token_usage_enabled():
        return None
    return await run_inference(lambda: _count_tokens_sync(model, texts))


def _record_embedding_metrics(
    model_name: str, tokens: int | None, elapsed: float
) -> None:
    """Emit the Gen AI semconv metrics for one embedding call."""
    try:
        GEN_AI_OPERATION_DURATION.labels(
            EMBEDDING_SYSTEM, model_name, EMBEDDING_OPERATION
        ).observe(elapsed)
        if tokens:
            GEN_AI_TOKEN_USAGE.labels(EMBEDDING_SYSTEM, model_name, "input").observe(
                tokens
            )
    except Exception:  # silent-ok: metrics must not fail an embedding
        pass


_MODEL_CLASSES = ("SentenceTransformer", "CrossEncoder")


def _model_classes() -> tuple[Any, Any]:
    """``(SentenceTransformer, CrossEncoder)``, imported on first call.

    sentence-transformers pulls transformers, torch, scipy and sklearn (~2.2 s,
    ~3 000 modules: 85% of importing ``baselith.core.api.factory``, whose lifespan
    reaches this module via ``baselith.core.services.indexing``). Resolved names are
    cached as module globals; one already there (a test's ``mock.patch``)
    wins. Either is ``None`` without the ``[rag]`` extra.
    """
    namespace = globals()
    if not all(name in namespace for name in _MODEL_CLASSES):
        loaded: tuple[Any, Any] = (None, None)
        try:
            import sentence_transformers as _st  # type: ignore[import-untyped,unused-ignore]
        except ImportError:
            pass
        else:
            loaded = (_st.SentenceTransformer, _st.CrossEncoder)
        namespace.setdefault("SentenceTransformer", loaded[0])
        namespace.setdefault("CrossEncoder", loaded[1])
    return namespace["SentenceTransformer"], namespace["CrossEncoder"]


def __getattr__(name: str) -> Any:
    """PEP 562: resolve ``SentenceTransformer`` / ``CrossEncoder`` lazily."""
    if name in _MODEL_CLASSES:
        sentence_transformer, cross_encoder = _model_classes()
        return sentence_transformer if name == "SentenceTransformer" else cross_encoder
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _require_sentence_transformers() -> None:
    """Ensure sentence-transformers is available before using RAG models."""
    sentence_transformer, cross_encoder = _model_classes()
    if sentence_transformer is None or cross_encoder is None:
        raise RuntimeError(
            "sentence-transformers is not installed. "
            "Install the optional extra with: pip install 'baselith-core[rag]'"
        )


class CachedEmbedder:
    """
    Wrapper around SentenceTransformer with caching capabilities.

    Caches embeddings to reduce computation for repeated texts.

    Example:
        ```python
        embedder = get_embedder()
        embedding = embedder.encode("Hello world")
        ```
    """

    def __init__(
        self,
        model: SentenceTransformer,
        cache: TTLCache | RedisTTLCache | None = None,
        cache_backend: str = "memory",
        redis_url: str | None = None,
        redis_prefix: str = "cache",
        cache_ttl: int = 3600,
    ):
        """
        Initialize cached embedder.

        Args:
            model: SentenceTransformer model instance
            cache: Optional external cache instance
            cache_backend: Cache backend type ("redis" or "memory")
            redis_url: Redis connection URL (required if backend is redis)
            redis_prefix: Prefix for redis keys
            cache_ttl: Cache TTL in seconds
        """
        self.model = model
        self._cache = cache
        #: Resolved once: every cache key is scoped by it, so two models of the
        #: same width cannot answer for each other (see :func:`baselith.core.nlp.roles.cache_key`).
        self._model_id = _model_name(model)
        billed_as = getattr(model, "billed_as", None)
        #: The pricing id when the model is a paid API; a local one costs nothing.
        self._billed_as = billed_as if isinstance(billed_as, str) else None

        if self._cache is None:
            try:
                if cache_backend == "redis" and redis_url:
                    redis_client = create_redis_client(redis_url)
                    # Vectors as raw float32 bytes (a quarter of the JSON size),
                    # under a versioned prefix: entries written as JSON by an
                    # earlier release live under ``...:embed:<dim>`` and are simply
                    # never read.
                    self._cache = RedisVectorCache(
                        redis_client,
                        prefix=f"{redis_prefix}:embed:v2:{model.get_sentence_embedding_dimension()}",
                        default_ttl=cache_ttl,
                    )
                else:
                    self._cache = TTLCache(maxsize=10000, ttl=cache_ttl)
            except Exception as e:
                logger.warning(f"[embedder] Failed to initialize cache: {e}")

        # Coalesces concurrent misses for the same single text (keyed by the
        # same `cache_key` the cache uses, so the lock is scoped per model as
        # well as per text) so a popular query is encoded once instead of once
        # per concurrent caller.
        #
        # The cross-worker layer needs a cache shared between pods, out of which
        # a worker that loses the lock reads the winner's embedding. Decided on
        # the *resolved* cache: when the Redis client above failed to build, a
        # lock over the local TTLCache would only add latency.
        resolved = self._cache
        shared = isinstance(resolved, RedisTTLCache)
        self._single_flight: LayeredSingleFlight[Any] = build_single_flight(
            shared_cache=shared,
            key_prefix=(
                f"{resolved.namespace}:sf"
                if isinstance(resolved, RedisTTLCache)
                else "baselithcore:singleflight:embed"
            ),
        )

    async def encode(
        self, sentences: str | list[str], **kwargs: Any
    ) -> list[float] | np.ndarray | list[np.ndarray]:
        """Embed the indexed (document) side; see :meth:`_embed`."""
        return await self._embed(sentences, DOCUMENT, **kwargs)

    async def encode_query(
        self, sentences: str | list[str], **kwargs: Any
    ) -> list[float] | np.ndarray | list[np.ndarray]:
        """Embed the search side: the model's ``encode_query`` when it has one
        (query prompt / ``BASELITH_EMBEDDING_QUERY_PREFIX``), cached apart."""
        return await self._embed(sentences, QUERY, **kwargs)

    async def _embed(
        self, sentences: str | list[str], role: str, **kwargs: Any
    ) -> list[float] | np.ndarray | list[np.ndarray]:
        """
        Encode sentences to embeddings with caching (async).

        Wrapped in an OTel Gen AI span (``gen_ai.operation.name=embeddings``)
        so the inference that produces a query vector shows up in the same
        trace as the retrieval and the completion it feeds. With
        ``VECTORSTORE_EMBEDDING_TOKEN_USAGE_ENABLED`` the span also carries
        ``gen_ai.usage.input_tokens`` for the texts that actually reached the
        model — cache hits cost nothing and are reported as such.

        Args:
            sentences: Text or list of texts to encode
            role: :data:`~baselith.core.nlp.roles.QUERY` or ``DOCUMENT``.
            **kwargs: Additional arguments for SentenceTransformer.encode

        Returns:
            Embedding(s) as numpy array(s)
        """
        from baselith.core.observability import get_tracer

        model_name = _model_name(self.model)
        inputs = 1 if isinstance(sentences, str) else len(list(sentences))
        encoded_texts: list[str] = []
        metered = new_metered_embedding(self._billed_as)
        provider = EMBEDDING_SYSTEM if metered is None else HOSTED_EMBEDDING_SYSTEM
        started = time.perf_counter()
        with get_tracer("embedding-service").start_span(
            f"{EMBEDDING_OPERATION} {model_name}",
            attributes={
                "gen_ai.operation.name": EMBEDDING_OPERATION,
                **provider_attributes(provider),
                "gen_ai.request.model": model_name,
                "gen_ai.baselith.input_count": inputs,
            },
        ) as span:
            try:
                vectors = await self._encode(
                    sentences, encoded_texts, role, metered, **kwargs
                )
                if metered is not None:
                    metered.settle()
                return vectors
            finally:
                elapsed = time.perf_counter() - started
                tokens = (
                    await _count_input_tokens(self.model, encoded_texts)
                    if metered is None
                    else record_hosted_usage(span, metered, elapsed)
                )
                span.set_attribute("gen_ai.baselith.encoded_count", len(encoded_texts))
                span.set_attribute(
                    "gen_ai.baselith.cache_hits", max(inputs - len(encoded_texts), 0)
                )
                if tokens is not None:
                    span.set_attribute("gen_ai.usage.input_tokens", tokens)
                if metered is None:
                    _record_embedding_metrics(model_name, tokens, elapsed)

    async def _encode(
        self,
        sentences: str | list[str],
        encoded_texts: list[str],
        role: str,
        metered: MeteredEmbedding | None = None,
        **kwargs: Any,
    ) -> list[float] | np.ndarray | list[np.ndarray]:
        """Cache lookup + model inference for :meth:`encode`.

        Args:
            sentences: Text or list of texts to encode.
            encoded_texts: Out-parameter; every text actually sent to the model
                is appended, so the caller can attribute token usage to the
                real inference rather than to the cache hits.
            role: Query or document side (picks the model method and the
                cache scope, see :func:`baselith.core.nlp.roles.cache_key`).
            metered: Checks and books the texts sent to a paid API.
            **kwargs: Passed through to ``SentenceTransformer.encode``.

        Returns:
            Embedding(s) as numpy array(s).
        """
        model_encode = model_encoder(self.model, role)
        _infer = inference(model_encode, metered, kwargs)

        # Passthrough if cache disabled (`is None`: an empty TTLCache is falsy)
        if self._cache is None:
            encoded_texts.extend(
                [sentences] if isinstance(sentences, str) else list(sentences)
            )
            if metered is not None:
                await metered.check()
            passthrough: np.ndarray | list[np.ndarray] = await _infer(sentences)
            return passthrough

        is_single = isinstance(sentences, str)
        inputs: list[str] = [sentences] if is_single else list(sentences)  # type: ignore[list-item]

        # 1. Identify hashes
        prompt = model_prompt(self.model, role)
        hashes = [cache_key(t, self._model_id, role, prompt) for t in inputs]

        # 2. Check cache
        results: list[Any] = [None] * len(inputs)
        missing_indices: list[int] = []
        missing_texts: list[str] = []

        if supports_batch(self._cache, "get_many"):
            cached_values = await self._cache.get_many(hashes)
        else:
            cached_values = [await self._cache.get(h) for h in hashes]
        for idx, cached_val in enumerate(cached_values):
            if cached_val is not None:
                results[idx] = cached_val
            else:
                missing_indices.append(idx)
                missing_texts.append(inputs[idx])

        # 3. Compute missing
        if metered is not None and missing_texts:
            await metered.check()
        if len(missing_texts) == 1:
            # Single-text miss, the stampede-prone shape: single-flight lets only
            # the first caller run the model. The batch path below is left
            # alone to preserve model-level batching.
            real_idx = missing_indices[0]

            async def _encode_and_fill() -> Any:
                encoded_texts.extend(missing_texts)
                emb = (await _infer(missing_texts))[0]
                await self._store_embeddings([(hashes[real_idx], emb)])
                return emb

            async def _recheck_shared() -> Any:
                # A worker that lost the cross-worker lock reads what the winner
                # published in _encode_and_fill. Ignored on the in-process path.
                assert self._cache is not None
                return await self._cache.get(hashes[real_idx])

            results[real_idx] = await self._single_flight.do(
                hashes[real_idx], _encode_and_fill, recheck=_recheck_shared
            )
        elif missing_texts:
            encoded_texts.extend(missing_texts)
            embeddings = await _infer(missing_texts)

            # 4. Update cache
            cache_updates: list[tuple[str, Any]] = []
            for i, emb in enumerate(embeddings):
                real_idx = missing_indices[i]
                results[real_idx] = emb
                cache_updates.append((hashes[real_idx], emb))

            await self._store_embeddings(cache_updates)

        # 5. Format Output. The return type genuinely depends on two runtime
        # flags, so the casts below are the honest spelling.
        final_results: np.ndarray | list[Any] = results

        if kwargs.get("convert_to_numpy", True):
            import numpy as np  # imported on first use: it is heavy, and only
            # the model-backed path needs it

            final_results = np.array(results)

        if is_single:
            return cast("list[float] | np.ndarray", final_results[0])

        return cast("np.ndarray | list[np.ndarray]", final_results)

    async def _store_embeddings(self, cache_updates: list[tuple[str, Any]]) -> None:
        """Write computed embeddings to the cache (batch API when available)."""
        if not cache_updates or self._cache is None:
            return
        if supports_batch(self._cache, "set_many"):
            await self._cache.set_many(cache_updates)
        else:
            for key, value in cache_updates:
                await self._cache.set(key, value)

    def __getattr__(self, name: str) -> Any:
        """Delegate other calls to model."""
        return getattr(self.model, name)


def _get_embedder(model_name: str) -> CachedEmbedder:
    """
    Get cached embedder instance.

    Args:
        model_name: Name of the SentenceTransformer model (optional, defaults to config)

    Returns:
        CachedEmbedder instance
    """
    vs_config = get_vectorstore_config()
    storage_config = get_storage_config()
    if _remote.use_remote_embedder(model_name):  # core EmbeddingService
        base_model: Any = _remote.RemoteEmbeddingModel()
    else:
        _require_sentence_transformers()
        sentence_transformer, _ = _model_classes()
        assert sentence_transformer is not None
        base_model = sentence_transformer(model_name)

    return CachedEmbedder(
        base_model,
        cache_backend=storage_config.cache_backend,
        redis_url=storage_config.cache_redis_url,
        redis_prefix=storage_config.cache_redis_prefix,
        cache_ttl=vs_config.embedding_cache_ttl,
    )


def _get_reranker(model_name: str) -> CrossEncoder:
    """
    Get cached reranker instance.

    Args:
        model_name: Name of the CrossEncoder model (optional, defaults to config)

    Returns:
        CrossEncoder instance
    """
    if _remote.use_remote_reranker(model_name):
        return cast("CrossEncoder", _remote.RemoteCrossEncoder())
    _require_sentence_transformers()
    _, cross_encoder = _model_classes()
    assert cross_encoder is not None
    # sentence-transformers ships no py.typed, so the constructor is `Any`.
    return cast("CrossEncoder", cross_encoder(model_name))


# Keyed on the resolved name: every spelling of "the configured model" —
# no argument, ``None``, the name itself — shares one loaded instance.
get_embedder = NamedModelCache(
    lambda: get_vectorstore_config().embedding_model, _get_embedder
)
get_reranker = NamedModelCache(lambda: get_chat_config().reranker_model, _get_reranker)


__all__ = [
    "EMBEDDING_OPERATION",
    "EMBEDDING_SYSTEM",
    "CachedEmbedder",
    "get_embedder",
    "get_reranker",
]
