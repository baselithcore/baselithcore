"""How one pgvector search is put on the wire.

Split out of :mod:`baselith.core.services.vectorstore.providers.pgvector_provider`
for the module size cap: binding the (large) query vector once, and running a
search inside the transaction its ``SET LOCAL`` settings need with as few round
trips as the pool's autocommit connections allow.
"""

from __future__ import annotations

import re
from typing import Any

__all__ = [
    "EXTVERSION_SQL",
    "bind_vector_once",
    "fetch_in_transaction",
    "version_tuple",
]

#: Release of the installed ``vector`` extension.
EXTVERSION_SQL = "SELECT extversion FROM pg_extension WHERE extname = 'vector'"


def version_tuple(raw: str) -> tuple[int, ...]:
    """``"0.8.1"`` -> ``(0, 8, 1)``; non-numeric parts end the tuple."""
    parts: list[int] = []
    for piece in raw.split("."):
        if not piece.isdigit():
            break
        parts.append(int(piece))
    return tuple(parts)


#: Placeholders in a statement built with positional ``%s``.
_PLACEHOLDER = re.compile(r"%s")


def bind_vector_once(
    sql: str, params: list[Any], vector: str
) -> tuple[str, dict[str, Any]]:
    """Rewrite positional placeholders as named ones, with ``vector`` bound once.

    Every parameter that *is* the encoded query vector (the same object, however
    many times the statement mentions it) shares the name ``q``; psycopg then
    sends it as a single ``$1`` the server reuses. The remaining values keep their
    order under the names ``p1``, ``p2``, ...

    Args:
        sql: The statement, with one ``%s`` per entry of ``params`` (and no
            literal ``%``).
        params: Its parameters, in placeholder order.
        vector: The encoded query vector; identified by identity, not equality.

    Returns:
        The rewritten statement and its parameters by name.
    """
    bound: dict[str, Any] = {"q": vector}
    values = iter(params)

    def _name(_match: re.Match[str]) -> str:
        value = next(values)
        if value is vector:
            return "%(q)s"
        name = f"p{len(bound)}"
        bound[name] = value
        return f"%({name})s"

    return _PLACEHOLDER.sub(_name, sql), bound


async def fetch_in_transaction(
    cur: Any, settings: list[str], sql: str, params: dict[str, Any]
) -> list[Any]:
    """Run ``sql`` after ``SET LOCAL`` statements, in one transaction.

    ``SET LOCAL`` only lives inside a transaction and the pool runs in
    autocommit, so the search needs one. On a connection with no transaction
    open it is opened by hand with the settings in the same message
    (``BEGIN; SET LOCAL ...; SET LOCAL ...``, one round trip instead of one per
    statement) and ended with a commit once the rows are read. When the
    connection is already inside a transaction (``DB_RLS_TENANT_SCOPE=transaction``
    binds every checkout to one, and a commit here would end *that* one and drop
    the tenant binding) the settings run in a nested ``transaction()`` instead.
    Nothing is left in a session setting: a transaction-mode pooler may serve the
    next statement from another backend.
    """
    from psycopg.pq import TransactionStatus

    # SET takes no bind parameters; see _search_settings for why the statement
    # text is safe.
    connection = cur.connection
    if connection.info.transaction_status == TransactionStatus.IDLE:
        await cur.execute("BEGIN; " + "; ".join(settings))  # nosec B608
        try:
            await cur.execute(sql, params)
            rows = list(await cur.fetchall())
            await connection.commit()
        except BaseException:
            await connection.rollback()
            raise
        return rows
    async with connection.transaction():
        for statement in settings:
            await cur.execute(statement)  # nosec B608
        await cur.execute(sql, params)
        return list(await cur.fetchall())
