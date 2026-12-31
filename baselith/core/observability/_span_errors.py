"""What a span may say about an exception that came out of the database.

A PostgreSQL error message quotes the row it refused (``Key (email)=(…) already
exists``), and a span is exported to a tracing backend that is not the database:
other people read it, it is kept on another schedule and erasure does not reach
it. The statement spans already export the exception class and the SQLSTATE
only (:mod:`baselith.core.db._spans`); the spans around them (the agent step,
the tool call, the request) recorded the message all the same, and with it the
stack trace, which prints the message of every exception in the chain.

Imported where a span fails, never at start-up.
"""

from __future__ import annotations

__all__ = ["database_error", "exportable_text"]

#: How far a chain of causes is followed.
_MAX_CHAIN = 8
#: Driver packages whose exceptions quote data even without a ``sqlstate``.
_DRIVERS = frozenset({"psycopg", "psycopg2", "psycopg_pool", "asyncpg"})


def database_error(exc: BaseException) -> BaseException | None:
    """The database error *exc* is, or was raised from or while handling.

    The chain is the one a printed traceback shows: the explicit cause, else
    the exception being handled unless ``from None`` hid it.
    """
    current: BaseException | None = exc
    for _ in range(_MAX_CHAIN):
        if current is None:
            return None
        if (
            isinstance(getattr(current, "sqlstate", None), str)
            or type(current).__module__.partition(".")[0] in _DRIVERS
        ):
            return current
        cause = current.__cause__
        if cause is None and not current.__suppress_context__:
            cause = current.__context__
        current = cause
    return None


def exportable_text(exc: BaseException) -> str | None:
    """The text a span may carry for *exc*, or ``None`` when its own message may go.

    Returns:
        ``<class> (SQLSTATE <code>)`` when a database error is in the chain (the
        class is that of *exc*, the code that of the database error), so neither
        the message nor a stack trace is exported; ``None`` otherwise.
    """
    found = database_error(exc)
    if found is None:
        return None
    state = getattr(found, "sqlstate", None)
    detail = f"SQLSTATE {state}" if isinstance(state, str) and state else "database"
    return f"{type(exc).__name__} ({detail})"
