"""How a failed job's call and its caps are captured for the dead-letter record.

Split from :mod:`baselith.core.task_queue.dead_letter` (module size cap): the
redaction and the bounded JSON encoding of the arguments, and the sentinel that
says "not captured".
"""

from __future__ import annotations

import json
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.observability.redaction import redact_sensitive

logger = get_logger(__name__)

__all__ = [
    "MAX_ARGS_CHARS",
    "UNAVAILABLE_ARGS",
    "encode_args",
    "record_json",
    "record_meta",
    "redact_call",
]

#: Cap on the stored argument encodings. A failed bulk job can carry megabytes
#: of payload, and the DLQ is a diagnostic record, not a copy of the input.
MAX_ARGS_CHARS = 4000

#: Stored in ``args_json``/``kwargs_json`` when the real arguments could not be
#: captured (unserialisable, oversized, or redaction failed). It must be
#: distinguishable from ``"[]"``/``"{}"`` — those mean "the call genuinely took
#: no arguments", and conflating the two replays ``func()`` with everything
#: silently dropped. Records written before this field existed decode to the
#: same sentinel, for the same reason.
UNAVAILABLE_ARGS = ""


def redact_call(args: Any, kwargs: Any) -> tuple[list[Any], dict[str, Any]] | None:
    """Return ``(args, kwargs)`` with secrets masked, or ``None`` on failure.

    Reuses the structlog redaction processor, so the DLQ and the logs agree on
    what counts as a secret instead of maintaining a second key list. ``None``
    means "could not be captured" and must not be confused with an empty call.
    """
    payload: dict[str, Any] = {"args": list(args or ()), "kwargs": dict(kwargs or {})}
    try:
        cleaned = dict(redact_sensitive(None, "", payload))
    except Exception as exc:  # redaction must never block a dead-letter write
        logger.debug("DLQ redaction failed, arguments not captured: %s", exc)
        return None
    safe_args = cleaned.get("args")
    safe_kwargs = cleaned.get("kwargs")
    if not isinstance(safe_args, (list, tuple)) or not isinstance(safe_kwargs, dict):
        return None
    return list(safe_args), dict(safe_kwargs)


def encode_args(value: Any) -> str:
    """JSON-encode call arguments, bounded and never raising.

    Returns :data:`UNAVAILABLE_ARGS` when the value cannot be represented
    compactly; replay then refuses the record rather than guessing.
    """
    try:
        encoded = json.dumps(value, default=str)
    except Exception:  # silent-ok: unserialisable args ⇒ record stays, replay refuses
        return UNAVAILABLE_ARGS
    return encoded if len(encoded) <= MAX_ARGS_CHARS else UNAVAILABLE_ARGS


#: Bound on a stored record: identifiers, scope and tool names, never a payload.
_MAX_RECORD_CHARS = 8000

#: What is stored for a cap that was present and could not be: a principal that
#: holds nothing, and no readable run policy (which locks the replay), never "none".
_UNSTORABLE = '{"scopes": []}'


def record_json(meta: dict[str, Any], key: str) -> str:
    """The cap ``key`` of a job's metadata as stored, or ``""`` when it had none.

    The caps are its principal and its run policy. Only the absence of the key means
    "no cap"; one that cannot be encoded is stored as one that allows nothing.
    """
    if key not in meta:
        return ""
    try:
        encoded = json.dumps(meta[key], default=str)
    except Exception:  # silent-ok: stored as a cap that allows nothing
        return _UNSTORABLE
    return encoded if len(encoded) <= _MAX_RECORD_CHARS else _UNSTORABLE


def record_meta(key: str, stored: str) -> dict[str, Any]:
    """``{key: ...}`` for a replayed job, empty when the record had none.

    A stored value that does not parse is passed on as the unreadable thing it is
    (the worker then binds a cap that allows nothing), not dropped.
    """
    if not stored:
        return {}
    try:
        return {key: json.loads(stored)}
    except ValueError:
        return {key: stored}
