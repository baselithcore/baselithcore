"""The URLs an HTTP span carries, masked like the ones in the logs.

The instrumentation records the whole URL of every call, outbound and inbound, and
with it whatever credential the URL holds: a ``?key=``, a capability path. The logs
mask those (:mod:`baselith.core.observability.url_masking`); these hooks apply the
same rule to the span, before any exporter or in-process reader sees it finished.

Each hop of a redirect is a span of its own, so both hooks run for each.
"""

from __future__ import annotations

from typing import Any, Final

from baselith.core.observability.logging import get_logger
from baselith.core.observability.redaction import _REDACTED
from baselith.core.observability.url_masking import mask_url, mask_urls_in_text

__all__ = ["httpx_hooks", "mask_server_span", "mask_span_urls"]

logger = get_logger(__name__)

#: Attributes whose whole value is a URL, under the old and the current semantic
#: conventions, and the headers (captured only when an operator asks for them)
#: that hold one. ``Location`` may be relative, which no search for ``://`` finds.
_URL_ATTRIBUTES: Final = frozenset(
    {"http.url", "url.full", "http.target", "url.path"}
) | {
    f"http.{side}.header.{name}"
    for side, name in (
        ("request", "referer"),
        ("response", "location"),
        ("response", "content_location"),
    )
}


def _masked(key: str, value: Any) -> Any:
    if isinstance(value, str):
        if key == "url.query":
            return mask_url(f"?{value}").removeprefix("?")
        return mask_url(value) if key in _URL_ATTRIBUTES else mask_urls_in_text(value)
    if isinstance(value, list | tuple):
        return [_masked(key, item) for item in value]
    return value


def mask_span_urls(span: Any, prefix: str = "") -> None:
    """Mask every URL in the attributes *span* has so far.

    Never raises, because it runs inside the caller's request: an attribute that
    cannot be masked is withheld and the failure logged.

    Args:
        span: An SDK span that has not ended. One that is not recording has no
            attributes to export and is left alone.
        prefix: Only the attributes whose name starts with it. A masked URL is
            not masked again: that would change the digests it shows.
    """
    if not span.is_recording():
        return
    for key, value in dict(getattr(span, "attributes", None) or {}).items():
        if not key.startswith(prefix):
            continue
        try:
            masked = _masked(key, value)
        except Exception as exc:
            logger.warning(
                "span_url_not_masked",
                extra={"attribute": key, "error": type(exc).__name__},
            )
            masked = _REDACTED
        if masked != (list(value) if isinstance(value, tuple) else value):
            span.set_attribute(key, masked)


def mask_server_span(span: Any, _scope: Any) -> None:
    """The ``server_request_hook`` of the FastAPI instrumentation.

    ``http.route`` keeps the template, so a masked path still says which route
    answered.
    """
    mask_span_urls(span)


def httpx_hooks() -> dict[str, Any]:
    """The hooks ``HTTPXClientInstrumentor().instrument`` takes, sync and async."""

    def on_request(span: Any, *_: Any) -> None:
        mask_span_urls(span)

    def on_response(span: Any, *_: Any) -> None:
        mask_span_urls(span, prefix="http.response.header.")

    async def on_async_request(span: Any, *_: Any) -> None:
        on_request(span)

    async def on_async_response(span: Any, *_: Any) -> None:
        on_response(span)

    return {
        "request_hook": on_request,
        "response_hook": on_response,
        "async_request_hook": on_async_request,
        "async_response_hook": on_async_response,
    }
