"""JSON text for :class:`~baselith.core.optimization.caching.RedisCache` values."""

from __future__ import annotations

import json
from typing import Any

from baselith.core.utils import jsoncodec


def _dumps(value: Any) -> str:
    """Serialise a cache value to compact JSON text.

    This class is the vector store's embedding cache: the encoder runs on the
    event loop for every vector, so it is the C encoder behind
    :mod:`baselith.core.utils.jsoncodec`, called once. The text stays plain
    JSON, so entries written by any earlier encoder are read by this decoder.
    """
    text: str = jsoncodec.dumps(value).decode()
    return text


def _loads(text: str) -> Any:
    """Parse cached JSON text; raises ``json.JSONDecodeError`` on non-JSON.

    The stdlib parser, not the codec's: an entry an older encoder wrote may hold
    ``NaN``/``Infinity``, which the codec refuses but a cache hit must still read.
    """
    return json.loads(text)


__all__ = ["_dumps", "_loads"]
