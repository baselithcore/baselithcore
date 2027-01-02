"""Tell an answered chat turn from a failed one that came back as a 200.

A failed run answers ``/chat`` with 200 and ``"error": true``, unless the server
has ``CHAT_ERROR_STATUS_CODES`` on. A stream has already sent its 200 when it
fails: it ends with ``event: error`` with that setting on, with the failure
notice as ordinary text without it. A load run that counted those as answers
would report the latency of a model that never replied.

No Locust import: the unit suite tests these rules without the ``load`` extra.
"""

from __future__ import annotations

import json

__all__ = ["chat_failure", "frame_failure"]

#: How a failure notice starts, for a stream without ``event: error`` and for a
#: server older than the ``error`` field.
_NOTICES = (
    "[ERROR]",
    "An error occurred",
    "Error processing request",
    "Request aborted",
)


def _notice(text: str) -> str | None:
    text = text.strip()
    return f"failure notice: {text[:80]}" if text.startswith(_NOTICES) else None


def chat_failure(body: str) -> str | None:
    """Why a 200 from ``/chat`` is not an answer, or ``None`` when it is one.

    Args:
        body: The response body.
    """
    try:
        payload = json.loads(body)
    except ValueError:
        return "the body is not JSON"
    if not isinstance(payload, dict):
        return "the body is not a chat response"
    if payload.get("error"):
        return f"failed run: {payload.get('error_code') or 'run_failed'}"
    answer = str(payload.get("answer") or "")
    return _notice(answer) if answer.strip() else "the answer is empty"


def frame_failure(line: str) -> str | None:
    """Why one line of the event stream means the run failed, else ``None``.

    Args:
        line: A decoded line of the ``text/event-stream`` body.
    """
    field, _, value = line.partition(":")
    value = value.removeprefix(" ")
    if field == "event" and value.strip() == "error":
        return "the stream ended with event: error"
    return _notice(value) if field == "data" else None
