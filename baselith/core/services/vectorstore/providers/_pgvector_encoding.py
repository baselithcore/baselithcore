"""Text encoding of a vector for the pgvector ``vector`` type."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from baselith.core.utils import jsoncodec

#: Every byte a JSON array of plain numbers can contain.
_NUMERIC_ARRAY_BYTES = b"0123456789eE.+-,[]"


def _encode_vector(vector: Sequence[float]) -> str:
    """pgvector text encoding: '[0.1,0.2,...]'.

    A JSON array of floats *is* that encoding, and the codec writes the same
    shortest round-trip digits ``repr`` does, in one C call instead of the
    per-float Python join this replaced (which held the event loop for ~0.25 ms
    per 1024-dimension vector, on every point of every upsert). Anything
    that does not come out as bare numbers (a numpy array, a non-finite value
    written as ``null``, a bool, a numeric string) takes the explicit float
    path instead.
    """
    if type(vector) is list:
        try:
            encoded: bytes = jsoncodec.dumps(vector)
        except TypeError:
            encoded = b"?"
        if not encoded.translate(None, _NUMERIC_ARRAY_BYTES):
            text: str = encoded.decode()
            return text
    return "[" + ",".join(repr(float(v)) for v in vector) + "]"


def _encode_points(points: Sequence[dict[str, Any]]) -> list[tuple[str, str, str]]:
    """``(id, vector text, payload JSON)`` of each point, for an upsert.

    Meant for ``asyncio.to_thread``: a float is written as its shortest
    round-trip digits, about a quarter of a millisecond per 1,024-dimension
    vector, so a 500-point batch encoded inline held the event loop for an
    eighth of a second. In a thread the loop gets its turn back every few
    milliseconds.
    """
    return [
        (
            str(point["id"]),
            _encode_vector(point["vector"]),
            jsoncodec.dumps(point.get("payload", {})).decode(),
        )
        for point in points
    ]


__all__ = ["_encode_points", "_encode_vector"]
