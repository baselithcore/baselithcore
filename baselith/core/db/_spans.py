"""OpenTelemetry client spans for SQL statements (``TELEMETRY_DB_SPANS_ENABLED``).

Off by default. When on, the tracking cursors open one ``CLIENT`` span per
statement, and only under a span that is already being recorded: a sampled-out
request, a background poll and a process without the OTel SDK create none.

What a span carries is chosen so that it can never carry data. Repository code
passes values as parameters, but a plugin may inline them, and a PostgreSQL
error message quotes the offending row (``Key (email)=(…) already exists``). So
the statement text, its parameters and the error message are never exported:
the span names the operation and the table (``SELECT documents``) and, on
failure, the exception class and the SQLSTATE.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Any

__all__ = ["db_span", "summarise"]

#: Longer statements (bulk ``VALUES`` lists) are summarised from their head: a
#: write names its table there, and scanning megabytes would cost more than the
#: span is worth.
_MAX_SCAN_CHARS = 4096

_NOISE = re.compile(r"'(?:[^']|'')*'|--[^\n]*|/\*.*?\*/", re.DOTALL)
_OPEN_QUOTING = re.compile(r"['\\$]")
_GROUP = re.compile(r"\([^()]*\)")
_NAME = r'((?:"[^"]+"|\w+)(?:\.(?:"[^"]+"|\w+))?)'
_WRITE = re.compile(
    rf"(?:INSERT\s+INTO|UPDATE(?:\s+ONLY)?|DELETE\s+FROM(?:\s+ONLY)?)\s+{_NAME}",
    re.IGNORECASE,
)
_FROM = re.compile(rf"(?<!DISTINCT )\bFROM\s+(?:ONLY\s+)?{_NAME}", re.IGNORECASE)
_VERB = re.compile(r"[A-Za-z]+")
#: A table name a span may carry: ``schema.table``, each of words and spaces at
#: Postgres's own length. A quoted name can hold anything, a caller's text included.
_PLAIN_TABLE = re.compile(r"[\w ]{1,63}(?:\.[\w ]{1,63})?")


@lru_cache(maxsize=512)
def summarise(statement: str) -> tuple[str, str | None]:
    """The operation and the main table of *statement*.

    Literals and comments are removed first, and ``FROM`` is only read outside
    parentheses, so neither ``EXTRACT(EPOCH FROM created_at)`` nor a quoted
    value can be mistaken for a table.

    Args:
        statement: SQL text (at most :data:`_MAX_SCAN_CHARS` of it).

    Returns:
        The upper-case verb (``UNKNOWN`` when there is none) and the table, or
        ``None`` when the statement does not name one plainly.
    """
    text = _NOISE.sub(" ", statement).lstrip(" \t\r\n(")
    verb_match = _VERB.match(text)
    if verb_match is None:
        return "UNKNOWN", None
    verb = verb_match.group().upper()
    if verb in {"INSERT", "UPDATE", "DELETE"}:
        found = _WRITE.match(text)
    elif verb == "SELECT" and not _OPEN_QUOTING.search(text):
        previous = None
        while previous != text:
            previous, text = text, _GROUP.sub(" ", text)
        found = _FROM.search(text)
    else:
        # Quoting left over (a truncated literal, a backslash escape, ``$$``):
        # what follows may be data, so no table is better than a wrong one.
        found = None
    table = found.group(1).replace('"', "") if found else None
    if table is not None and not _PLAIN_TABLE.fullmatch(table):
        table = None
    return verb, table


def _text(query: Any) -> str:
    """The head of *query* as text, whatever psycopg accepts as a query."""
    if isinstance(query, bytes):
        return query[:_MAX_SCAN_CHARS].decode("utf-8", "replace")
    if not isinstance(query, str):
        query = query.as_string(None)
    return str(query[:_MAX_SCAN_CHARS])


@contextmanager
def _recorded(query: Any) -> Iterator[None]:
    """Run the block inside a client span describing *query*."""
    from opentelemetry import trace

    try:
        verb, table = summarise(_text(query))
    except Exception:  # silent-ok: an exotic query object must still run
        verb, table = "UNKNOWN", None
    summary = f"{verb} {table}" if table else verb
    attributes = {
        "db.system.name": "postgresql",
        "db.operation.name": verb,
        "db.query.summary": summary,
    }
    if table:
        attributes["db.collection.name"] = table
    span = trace.get_tracer("baselith.db").start_span(
        summary, kind=trace.SpanKind.CLIENT, attributes=attributes
    )
    try:
        yield
    except BaseException as exc:
        span.set_attribute("error.type", type(exc).__qualname__)
        sqlstate = getattr(exc, "sqlstate", None)
        if isinstance(sqlstate, str):
            span.set_attribute("db.response.status_code", sqlstate)
        span.set_status(trace.StatusCode.ERROR)
        raise
    finally:
        span.end()


@contextmanager
def db_span(query: Any) -> Iterator[None]:
    """Trace one statement when the current request is being recorded.

    The tracking cursors call it only with ``TELEMETRY_DB_SPANS_ENABLED`` on.

    Args:
        query: The query object handed to psycopg.
    """
    from opentelemetry import trace

    if not trace.get_current_span().is_recording():
        yield
        return
    with _recorded(query):
        yield
