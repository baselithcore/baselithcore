"""
Embedding Cache for VectorStore.

Extracted from service.py to keep per-file LOC under 500.
Provides cached embedding generation with Redis backing.
"""

import inspect
from typing import Any, Protocol, runtime_checkable

from baselith.core.observability.logging import get_logger
from baselith.core.optimization.caching import RedisCache

logger = get_logger(__name__)

#: Key namespace of the binary entries. The JSON entries an earlier release
#: wrote live under ``embedding`` and are simply never read again (they expire
#: with their TTL); a replica still on that release never reads these.
EMBEDDING_CACHE_PREFIX = "embedding:v2"


class EmbeddingVectorCache(RedisCache):
    """The index-time embedding cache, vectors stored as raw ``float32``.

    The generic :class:`RedisCache` writes a value as JSON. For a vector that
    is ~20 kB of decimal text per 1,024 dimensions, built and parsed on the
    event loop: a 2,000-chunk indexing batch held the loop for about half a
    second on the write and a third of a second on a warm read. Here a vector
    is the 4 bytes per dimension the model produced
    (:func:`baselith.core.cache.redis_vector.encode_vector`), a quarter of the
    Redis memory as well.

    Everything else is :class:`RedisCache`: the tenant-scoped key, the TTL, and
    a Redis error that is logged and read as a miss, never raised.
    A hit comes back as a list of floats, the type a miss produces; the values
    are the ``float32`` the vector store keeps anyway.
    """

    #: The batch writer may hand over array rows as the model returned them.
    accepts_arrays = True

    def __init__(self, default_ttl: int | None = None) -> None:
        super().__init__(prefix=EMBEDDING_CACHE_PREFIX, default_ttl=default_ttl)
        if not self._enabled:
            return
        try:
            from baselith.core.cache.redis_cache import create_redis_client

            # A bytes client: the entries are not text.
            self._client = create_redis_client(self.config.cache_redis_url)
        except Exception as e:
            logger.warning(f"Failed to connect to Redis: {e}. RedisCache disabled.")
            self._client, self._enabled = None, False

    @staticmethod
    def _decode(data: Any) -> Any | None:
        from baselith.core.cache.redis_vector import decode_vector

        if not data:
            return None
        raw = data.encode() if isinstance(data, str) else bytes(data)
        try:
            vector = decode_vector(raw)
        except ValueError:
            return None  # an unreadable entry is a miss, and is overwritten
        return vector.tolist() if hasattr(vector, "tolist") else vector

    async def get(self, key: str) -> Any | None:
        """The cached vector for ``key``, or ``None``."""
        found = await self.get_many([key])
        return found[0] if found else None

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        """Store one vector."""
        await self.set_many([(key, value)], ttl=ttl)

    async def get_many(self, keys: list[str]) -> list[Any | None]:
        """One ``MGET``; a missing or unreadable entry is ``None``."""
        if not keys:
            return []
        if not self._enabled or not self._client:
            return [None] * len(keys)
        try:
            values = await self._client.mget([self._make_key(key) for key in keys])
            return [self._decode(data) for data in values]
        except Exception as e:
            logger.warning(f"Redis mget error for {len(keys)} keys: {e}")
            return [None] * len(keys)

    async def set_many(
        self,
        mapping: "dict[str, Any] | list[tuple[str, Any]]",
        ttl: int | None = None,
    ) -> None:
        """One pipeline of ``SET ... EX``."""
        from baselith.core.cache.redis_vector import encode_vector

        if not self._enabled or not self._client:
            return
        items = list(mapping.items() if isinstance(mapping, dict) else mapping)
        if not items:
            return
        try:
            effective_ttl = ttl if ttl is not None else self.default_ttl
            pipe = self._client.pipeline(transaction=False)
            for key, value in items:
                pipe.set(self._make_key(key), encode_vector(value), ex=effective_ttl)
            await pipe.execute()
        except Exception as e:
            logger.warning(f"Redis set_many error for {len(items)} keys: {e}")


def _supports_batch_get(cache: Any) -> bool:
    return callable(getattr(type(cache), "get_many", None))


def _supports_batch_set(cache: Any) -> bool:
    return callable(getattr(type(cache), "set_many", None))


async def _encode_raw(embedder: "EmbedderProtocol", texts: list[str]) -> Any:
    """The vectors as the embedder returned them (an array, or a list)."""
    vectors = embedder.encode(texts, convert_to_numpy=True)
    if inspect.isawaitable(vectors):
        vectors = await vectors
    return vectors


def _as_lists(vectors: Any) -> list[Any]:
    if hasattr(vectors, "tolist"):
        listed: list[Any] = vectors.tolist()
        return listed
    encoded: list[Any] = vectors
    return encoded


async def _encode_texts(embedder: "EmbedderProtocol", texts: list[str]) -> list[Any]:
    return _as_lists(await _encode_raw(embedder, texts))


@runtime_checkable
class EmbedderProtocol(Protocol):
    """Protocol for Embedder used in VectorStore."""

    def encode(
        self,
        sentences: str | list[str],
        batch_size: int = 32,
        show_progress_bar: bool | None = None,
        output_value: str = "sentence_embedding",
        convert_to_numpy: bool = True,
        convert_to_tensor: bool = False,
        device: str | None = None,
        normalize_embeddings: bool = False,
    ) -> Any:
        """
        Encode sentences into embeddings.

        Args:
            sentences: Single string or list of strings to encode.
            batch_size: Size of batches for processing.
            show_progress_bar: Whether to display a progress indicator.
            output_value: The type of output (default 'sentence_embedding').
            convert_to_numpy: Whether to return numpy arrays.
            convert_to_tensor: Whether to return torch tensors.
            device: Computation device (e.g., 'cpu', 'cuda').
            normalize_embeddings: Whether to normalize output vectors.

        Returns:
            Computed embeddings.
        """
        ...


def _cache_key(text: str, model_id: str, prompt: str = "", dim: int = 0) -> str:
    """Key scoped to the text, the model, the document prompt and the width.

    Same scheme as the query side (:func:`baselith.core.nlp.roles.cache_key`, used by
    ``CachedEmbedder``) for the indexed role: a changed
    ``BASELITH_EMBEDDING_DOCUMENT_PREFIX`` (or a model's own document prompt)
    produces a different vector, so it must never be answered from an entry
    cached under the old one. The dimension is folded into the model scope
    because, unlike ``CachedEmbedder``'s Redis prefix, this cache's prefix
    does not carry it.
    """
    from baselith.core.nlp.roles import DOCUMENT, cache_key

    scope = f"{model_id}@{dim}" if dim else model_id
    return cache_key(text, scope, DOCUMENT, prompt)


async def _document_prompt(embedder: Any) -> str:
    """The prompt ``embedder`` prepends to documents (``""`` when none).

    Looks through the wrappers the runtime hands to indexing: a
    ``LazyEmbedder`` is loaded (indexing is about to encode anyway) and a
    ``CachedEmbedder`` exposes the underlying model as ``.model``.
    """
    from baselith.core.nlp.roles import DOCUMENT, model_prompt

    if callable(getattr(type(embedder), "aload", None)):
        embedder = await embedder.aload()
    prompt = model_prompt(embedder, DOCUMENT)
    if prompt:
        return prompt
    inner = getattr(embedder, "model", None)
    return model_prompt(inner, DOCUMENT) if inner is not None else ""


async def get_embeddings_cached(
    embedder: EmbedderProtocol,
    texts: list[str],
    cache: Any,
    model_id: str = "",
    dim: int = 0,
) -> list[Any]:
    """
    Get embeddings for a list of texts, using cache when available.

    Args:
        embedder: Embedder instance implementing EmbedderProtocol
        texts: List of texts to embed
        cache: Redis cache instance (or None)
        model_id: Embedding model identifier (prevents cross-model collisions)
        dim: Embedding dimension (prevents cross-width collisions; 0 = unscoped)

    Returns:
        List of embedding vectors
    """
    if not cache:
        return await _encode_texts(embedder, texts)

    vectors_map: dict[int, Any] = {}
    missing_indices: list[int] = []
    missing_texts: list[str] = []
    prompt = await _document_prompt(embedder)
    cache_keys = [_cache_key(text, model_id, prompt, dim) for text in texts]

    # Check cache
    if _supports_batch_get(cache):
        cached_vectors = await cache.get_many(cache_keys)
        for i, cached_vector in enumerate(cached_vectors):
            if cached_vector is not None:
                vectors_map[i] = cached_vector
            else:
                missing_indices.append(i)
                missing_texts.append(texts[i])
    else:
        for i, key in enumerate(cache_keys):
            cached_vector = await cache.get(key)
            if cached_vector is not None:
                vectors_map[i] = cached_vector
            else:
                missing_indices.append(i)
                missing_texts.append(texts[i])

    # Encode missing
    if missing_texts:
        raw_vectors = await _encode_raw(embedder, missing_texts)
        new_vectors = _as_lists(raw_vectors)
        # A cache that stores arrays is given the model's own rows: turning the
        # floats just listed back into an array would cost more than the write.
        stored = raw_vectors if getattr(cache, "accepts_arrays", False) else new_vectors

        # Update cache and map
        cache_updates: list[tuple[str, Any]] = []
        for i, vector, row in zip(missing_indices, new_vectors, stored, strict=True):
            cache_updates.append((cache_keys[i], row))
            vectors_map[i] = vector

        if cache_updates:
            if _supports_batch_set(cache):
                await cache.set_many(cache_updates)
            else:
                for key, vector in cache_updates:
                    await cache.set(key, vector)

    # Reconstruct order
    return [vectors_map[i] for i in range(len(texts))]
