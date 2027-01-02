"""What a span may say about an exception that quotes data or a credential.

A PostgreSQL error message quotes the row it refused (``Key (email)=(…) already
exists``), and a span is exported to a tracing backend that is not the database:
other people read it, it is kept on another schedule and erasure does not reach
it. The statement spans already export the exception class and the SQLSTATE
only (:mod:`baselith.core.db._spans`); the spans around them (the agent step,
the tool call, the request) recorded the message all the same, and with it the
stack trace, which prints the message of every exception in the chain.

An HTTP client's error does the same with the URL of the call (``… for url
'https://api.example.com/v1?key=…'``), so a URL in a message is masked like the
ones in the logs.

An SDK of a model provider puts the response body in its message, and a server
may quote the prompt or a header in it. The framework's own LLM errors name the
failure without that text, but the stack trace prints the SDK's error under them.

Imported where a span fails, never at start-up.
"""

from __future__ import annotations

from collections.abc import Iterator

__all__ = ["database_error", "exportable_text"]

#: How far a chain of causes is followed.
_MAX_CHAIN = 8
#: Driver packages whose exceptions quote data even without a ``sqlstate``.
_DRIVERS = frozenset({"psycopg", "psycopg2", "psycopg_pool", "asyncpg"})

#: Packages whose errors carry the body a model provider answered with.
_PROVIDER_SDKS = frozenset(
    {"anthropic", "botocore", "google", "huggingface_hub", "ollama", "openai"}
)
#: The package whose own errors name a provider's failure without that body.
_LLM_LAYER = "baselith.core.services.llm"


def _chain(exc: BaseException) -> Iterator[BaseException]:
    """*exc* and what led to it, as a printed traceback shows them.

    The explicit cause, else the exception being handled unless ``from None``
    hid it.
    """
    current: BaseException | None = exc
    for _ in range(_MAX_CHAIN):
        if current is None:
            return
        yield current
        cause = current.__cause__
        if cause is None and not current.__suppress_context__:
            cause = current.__context__
        current = cause


def database_error(exc: BaseException) -> BaseException | None:
    """The database error *exc* is, or was raised from or while handling."""
    for link in _chain(exc):
        if (
            isinstance(getattr(link, "sqlstate", None), str)
            or type(link).__module__.partition(".")[0] in _DRIVERS
        ):
            return link
    return None


def _without_urls(exc: BaseException) -> str | None:
    """The message of *exc* with its URLs masked, ``None`` when none needs it."""
    from baselith.core.observability.url_masking import mask_urls_in_text

    texts = [str(link) for link in _chain(exc)]
    if all(mask_urls_in_text(text) == text for text in texts):
        return None
    return mask_urls_in_text(texts[0])


def _without_provider_text(exc: BaseException) -> str | None:
    """What failed, when a provider's own error is in the chain; ``None`` otherwise."""
    roots = {type(link).__module__.partition(".")[0] for link in _chain(exc)}
    if roots.isdisjoint(_PROVIDER_SDKS):
        return None
    from baselith.core.observability.url_masking import mask_urls_in_text

    if type(exc).__module__.startswith(_LLM_LAYER):
        return mask_urls_in_text(str(exc))
    for carrier in (exc, getattr(exc, "response", None)):
        status = getattr(carrier, "status_code", None)
        if isinstance(status, int):
            return f"{type(exc).__name__} (HTTP {status})"
    return type(exc).__name__


def exportable_text(exc: BaseException) -> str | None:
    """The text a span may carry for *exc*, or ``None`` when its own message may go.

    Returns:
        ``<class> (SQLSTATE <code>)`` when a database error is in the chain (the
        class is that of *exc*, the code that of the database error); the failure
        without its text when a model provider's error is in the chain; the message
        with its URLs masked when one in the chain quotes a URL that is not plainly
        safe. Either way no stack trace is exported, since it would print the
        original messages. ``None`` otherwise.
    """
    found = database_error(exc)
    if found is None:
        return _without_provider_text(exc) or _without_urls(exc)
    state = getattr(found, "sqlstate", None)
    detail = f"SQLSTATE {state}" if isinstance(state, str) and state else "database"
    return f"{type(exc).__name__} ({detail})"
