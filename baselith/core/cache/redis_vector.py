"""Redis cache for embedding vectors, stored as raw float32 bytes.

:class:`~baselith.core.cache.redis_cache.RedisTTLCache` serializes values as JSON,
which is the right shape for the chat and rerank caches and the wrong one for a
vector: a 1,024-dimension embedding is ``tolist()``-ed into 1,024 Python floats and
written as ~19.7 kB of decimal text (every ``float32`` becomes a 17-digit
``float64``), then parsed back on every hit. As raw little-endian ``float32`` it is
4,097 bytes, a quarter of the Redis memory, network and parse time, with no digit
loss: the model produced ``float32`` to begin with.

**Format.** One marker byte ``0x00`` followed by the vector as ``<f4``. A JSON
document never starts with ``0x00``, so the marker is unambiguous, and the reader
accepts a JSON-encoded entry too (what :class:`RedisTTLCache` wrote under the same
key before this existed), returning it as a float32 array like any other. The
embedder keys these entries under a versioned prefix (``...:embed:v2:<dim>``), so
a deployment starts with those entries cold rather than reading old keys; the
tolerant reader means a stray old-format value never raises.

**Rolling deploys.** A replica still on the JSON-only cache that reads a binary
entry fails to parse it, logs, deletes the entry and treats it as a miss (the
cache's existing corrupt-entry handling): a recompute, never a wrong answer.

A hit comes back as a writable ``float32`` ``numpy`` array (``numpy`` is imported
on first use, so importing this module costs nothing).
"""

from __future__ import annotations

from typing import Any, cast

from baselith.core.cache.redis_cache import RedisTTLCache, _json_default
from baselith.core.utils import jsoncodec

__all__ = ["RedisVectorCache", "decode_vector", "encode_vector"]

#: First byte of a binary entry. JSON never starts with NUL.
_BINARY_MARKER = b"\x00"

_DTYPE = "<f4"


def encode_vector(value: Any) -> bytes:
    """``value`` as the marker byte plus little-endian float32.

    Anything that is not a one-dimensional vector keeps the generic JSON format
    rather than being refused.
    """
    import numpy as np

    try:
        vector = np.asarray(value, dtype=_DTYPE)
    except (TypeError, ValueError):
        payload: bytes = jsoncodec.dumps(value, default=_json_default)
        return payload
    if vector.ndim != 1:
        payload = jsoncodec.dumps(value, default=_json_default)
        return payload
    body: bytes = vector.tobytes()
    return _BINARY_MARKER + body


def decode_vector(data: bytes) -> Any:
    """A binary entry as a float32 array; a JSON entry parsed as before."""
    if data[:1] == _BINARY_MARKER:
        import numpy as np

        # ``copy()``: ``frombuffer`` is read-only and callers may normalize
        # in place.
        return np.frombuffer(data, dtype=_DTYPE, offset=1).copy()
    return cast(Any, jsoncodec.loads(data))


class RedisVectorCache(RedisTTLCache[Any, Any]):
    """:class:`RedisTTLCache` whose values are embedding vectors."""

    def _serialize_value(self, value: Any) -> bytes:
        """The vector as the marker byte plus little-endian float32."""
        return encode_vector(value)

    def _deserialize_value(self, data: bytes) -> Any:
        """A binary entry as a float32 array; a JSON entry parsed as before."""
        return decode_vector(data)
