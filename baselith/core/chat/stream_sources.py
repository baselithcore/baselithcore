"""The opt-in ``sources`` event of ``POST /chat/stream``.

The non-streaming ``POST /chat`` answer carries ``sources``: one descriptor per
cited document. The token stream used to drop them, because its chunk protocol
carries text only; the streaming RAG handler leaves them on the orchestration
context instead (``context["sources"]``), and :class:`~baselith.core.services.chat.stream_session.ChatStream`
exposes that entry as ``ChatStream.sources``.

This module turns it into one extra Server-Sent Event sent after the last
text chunk and before the terminal ``event: done``::

    id: 7
    event: sources
    data: {"sources":[{"source":"manual.pdf","document_id":"d1","score":0.91}]}

It is **opt-in per request**. The current SDKs and the bundled web UI skip
named events they do not know, but a client deployed before that reads every
frame that is not ``done`` or ``error`` as a text chunk, so an unannounced
``event: sources`` would appear inside its answer text. A client that
understands the event says so with the
``X-Baselith-Stream-Events: sources`` request header (a comma-separated list,
so later optional events can share it); a request without it receives the
stream it always received, byte for byte.

The event is sent only when the run actually produced sources, and only after
the stream ended normally: not when the client left, the wall-clock budget ran
out or the source failed. A replayed run (a retry under the same
``Idempotency-Key``) re-emits the recorded answer, which holds no sources, so
it has no ``sources`` event either.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.utils import jsoncodec

logger = get_logger(__name__)

#: Request header naming the optional stream events the client understands.
STREAM_EVENTS_HEADER = "x-baselith-stream-events"

#: The SSE event name (and the header token that asks for it).
SOURCES_EVENT = "sources"

#: Renders the event for a given ``id:``; ``None`` when there is nothing to send.
SourcesFrame = Callable[[int], str | None]

__all__ = [
    "SOURCES_EVENT",
    "STREAM_EVENTS_HEADER",
    "SourcesFrame",
    "accepts_sources_event",
    "sources_event",
    "sources_reader",
]


def accepts_sources_event(headers: Mapping[str, str]) -> bool:
    """Whether the request asked for the ``sources`` event.

    Args:
        headers: The request headers (any case-insensitive mapping, e.g.
            Starlette's ``Headers``; a plain dict must use lower-case names).

    Returns:
        ``True`` when :data:`STREAM_EVENTS_HEADER` lists ``sources``.
    """
    raw = headers.get(STREAM_EVENTS_HEADER) or ""
    return SOURCES_EVENT in {token.strip().lower() for token in raw.split(",")}


def sources_event(sources: list[dict[str, Any]], event_id: int | None = None) -> str:
    """Render the ``event: sources`` frame.

    Args:
        sources: The citation descriptors (one dict per cited document, the
            shape ``ChatResponse.sources`` declares).
        event_id: The event's ``id:`` field, when the stream numbers events.

    Returns:
        The wire-format event, terminated by the blank line SSE requires. The
        payload is one JSON object, ``{"sources": [...]}``, on a single
        ``data:`` line (JSON escapes every newline).
    """
    payload = jsoncodec.dumps({"sources": sources}).decode()
    id_line = f"id: {event_id}\n" if event_id is not None else ""
    return f"{id_line}event: {SOURCES_EVENT}\ndata: {payload}\n\n"


def _cited(stream: object) -> list[dict[str, Any]]:
    """The sources a finished chat stream cited, ``[]`` when it cited none."""
    from baselith.core.services.chat.service import response_sources

    return response_sources(getattr(stream, "sources", None)) or []


def sources_reader(headers: Mapping[str, str], stream: object) -> SourcesFrame | None:
    """The ``sources`` frame producer for one streamed response.

    Args:
        headers: The request headers.
        stream: The object ``handle_chat_stream_async`` returned. A
            :class:`~baselith.core.services.chat.stream_session.ChatStream`
            exposes ``sources``; anything else (a test double, a plain
            generator) cites nothing.

    Returns:
        ``None`` when the request did not opt in. Otherwise a callable that
        takes the ``id:`` to use and returns the rendered frame, or ``None``
        when the run cited no sources (or they could not be encoded: a
        finished answer is never failed over its citations).
    """
    if not accepts_sources_event(headers):
        return None

    def frame(event_id: int) -> str | None:
        try:
            cited = _cited(stream)
            return sources_event(cited, event_id) if cited else None
        except Exception:
            logger.warning("chat_stream_sources_unavailable", exc_info=True)
            return None

    return frame
