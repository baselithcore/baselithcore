"""JSON encoding and decoding on the standard library.

The framework used ``orjson`` for this. ``orjson`` 3.13.0, the newest release, is
affected by four memory-safety advisories with no fixed version anywhere in
its history (a heap overflow in ``dumps`` on a list of strings followed by
numbers, an out-of-bounds write when nested arrays close, a use-after-free in
``loads`` on a released ``memoryview``, and a key cache that lets a colliding
key overwrite another field). The framework encodes and decodes model output,
peer payloads and cached bodies with it, so each flaw was reachable in principle.

This module keeps the three behaviours callers relied on and nothing else:

* ``dumps`` returns compact UTF-8 ``bytes`` and writes what ``orjson`` wrote
  without being told how: ``datetime``/``date``/``time`` as RFC 3339,
  ``uuid.UUID`` as its text, ``enum.Enum`` as its value, a dataclass as an
  object of its fields, and a non-finite float as ``null`` (never the invalid
  ``NaN`` the stdlib would write). ``default`` is consulted only for what is
  left, as ``orjson`` did.
* ``sort_keys`` orders keys after turning every key into text, so a mapping
  that mixes ``int`` and ``str`` keys still produces one canonical form (the
  cache-key digest depends on it).
* ``loads`` accepts ``str``, ``bytes``, ``bytearray`` and ``memoryview``,
  copies a view before reading it, refuses ``NaN``/``Infinity``, and reports
  every malformed document, including an invalid UTF-8 one or one nested past
  the interpreter's recursion limit, as :class:`JSONDecodeError`, so a caller
  catches a single ``ValueError`` subclass.

The stdlib C encoder and scanner do the work, so the fast path is one call;
the slower normalisation pass runs only for a document that needed it.
"""

from __future__ import annotations

import dataclasses
import datetime
import enum
import functools
import json
import math
import uuid
from collections.abc import Callable
from typing import Any

#: Raised by :func:`loads` for any document that is not valid JSON.
JSONDecodeError = json.JSONDecodeError

_Default = Callable[[Any], Any]

_SEPARATORS = (",", ":")
_NON_FINITE = "Out of range float values are not JSON compliant"
_UNSUPPORTED: Any = object()


def _native(obj: Any) -> Any:
    """What the encoder writes for the types ``orjson`` handled itself."""
    if isinstance(obj, datetime.date | datetime.time):  # datetime is a date
        return obj.isoformat()
    if isinstance(obj, uuid.UUID):
        return str(obj)
    if isinstance(obj, enum.Enum):
        return obj.value
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: getattr(obj, f.name) for f in dataclasses.fields(obj)}
    return _UNSUPPORTED


def _chain(user: _Default | None) -> _Default:
    """The ``default`` hook: native types first, then the caller's, else a TypeError."""

    def default(obj: Any) -> Any:
        out = _native(obj)
        if out is not _UNSUPPORTED:
            return out
        if user is not None:
            return user(obj)
        raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")

    return default


@functools.lru_cache(maxsize=64)
def _encoder(default: _Default | None, sort_keys: bool) -> json.JSONEncoder:
    """One encoder per (hook, ordering): building one per call costs more than the call."""
    return json.JSONEncoder(
        ensure_ascii=False,
        allow_nan=False,
        separators=_SEPARATORS,
        sort_keys=sort_keys,
        default=_chain(default),
    )


def _key_text(key: Any) -> str:
    """A mapping key as the text it is written as (``orjson``'s non-string keys)."""
    if isinstance(key, str):
        return key
    if key is None or isinstance(key, bool | int | float):
        return json.dumps(key)
    native = _native(key)
    if native is _UNSUPPORTED or isinstance(native, dict):
        raise TypeError(
            f"keys must be str, int, float, bool or None, not {type(key).__name__}"
        )
    return native if isinstance(native, str) else json.dumps(native)


def _prepare(obj: Any, default: _Default | None) -> Any:
    """``obj`` rewritten into plain JSON values: finite floats, text keys, no objects.

    Only runs after the fast encode refused the document (a ``NaN`` or an
    ``Infinity`` it would have to write, or keys that cannot be ordered), so
    the common case never pays for the walk.
    """
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if obj is None or isinstance(obj, str | int):
        return obj
    if isinstance(obj, dict):
        return {_key_text(k): _prepare(v, default) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_prepare(v, default) for v in obj]
    return _prepare(_chain(default)(obj), default)


def dumps(
    obj: Any,
    *,
    default: _Default | None = None,
    sort_keys: bool = False,
) -> bytes:
    """Serialise ``obj`` to compact UTF-8 JSON.

    Args:
        obj: The value to encode.
        default: Called for an object the encoder cannot write itself (after the
            native types listed in the module docstring); returns a serialisable
            replacement or raises ``TypeError``.
        sort_keys: Order every mapping's keys, for a deterministic form.

    Returns:
        The document as ``bytes``.

    Raises:
        TypeError: An object nothing could serialise, or a key that is not text,
            a number, a boolean or ``None``.
        ValueError: A circular reference.
    """
    encoder = _encoder(default, sort_keys)
    try:
        text = encoder.encode(obj)
    except ValueError as exc:
        if _NON_FINITE not in str(exc):
            raise
        text = encoder.encode(_prepare(obj, default))
    except TypeError:
        if not sort_keys:
            raise
        # Mixed key types cannot be ordered until they are all text.
        text = encoder.encode(_prepare(obj, default))
    return text.encode("utf-8")


def _refuse_constant(name: str) -> Any:
    raise JSONDecodeError(f"{name} is not valid JSON", "", 0)


_DECODER = json.JSONDecoder(parse_constant=_refuse_constant)


def loads(data: str | bytes | bytearray | memoryview) -> Any:
    """Parse a JSON document.

    A ``bytearray`` or ``memoryview`` is copied first, so the parser never reads
    storage the caller may release or reuse while it runs.

    Raises:
        JSONDecodeError: The document is malformed, is not UTF-8, contains
            ``NaN``/``Infinity``, holds an integer past the interpreter's digit
            limit, or is nested too deeply to parse.
    """
    if isinstance(data, str):
        text = data
    else:
        try:
            text = bytes(data).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise JSONDecodeError(
                f"invalid UTF-8: {exc.reason}", "", exc.start
            ) from None
    try:
        return _DECODER.decode(text)
    except JSONDecodeError:
        raise
    except RecursionError:
        raise JSONDecodeError("document is nested too deeply", "", 0) from None
    except ValueError as exc:  # e.g. an integer past the interpreter's digit limit
        raise JSONDecodeError(str(exc), "", 0) from None


__all__ = ["JSONDecodeError", "dumps", "loads"]
