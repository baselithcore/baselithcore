"""Durable SQLite backends for the compliance subsystem.

The in-memory reference stores survive only for the process lifetime, which is
the wrong property for records an authority can ask to see years later: the AI
system registry is a long-lived artefact.

Storage follows the same rationale as :mod:`baselith.core.incidents.persistence` —
stdlib :mod:`sqlite3`, one JSON blob per record keyed by id, no new
dependencies, and a Protocol boundary that a Postgres implementation can take
over without touching service code. ``check_same_thread=False`` plus an internal
:class:`~threading.RLock` makes each store safe to share across the event loop
and worker threads; ``PRAGMA journal_mode=WAL`` keeps concurrent reads
non-blocking.

Every statement runs on a worker thread via :func:`asyncio.to_thread`: SQLite is
blocking disk I/O, and issuing it from a coroutine stalls the whole event loop
(every in-flight request with it) for the duration of the write. One
``to_thread`` hop covers a complete unit of work — lock, statement, fetch, JSON
decode and domain rehydration — so the round-trip cost is paid once, not once
per step.

:class:`SQLiteJsonStore` is public so that a store of any other record can reuse
the connection setup; :class:`SQLiteAiSystemStore` is the one store this package
ships.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from threading import RLock
from typing import Any

from baselith.core.compliance.types import AiSystem


class RecordExistsError(ValueError):
    """An insert-only record already exists under that id."""


class SQLiteJsonStore:
    """Single-table ``(id TEXT PRIMARY KEY, data TEXT)`` JSON store over SQLite.

    The base of the durable stores in this subsystem, public so a subclass can
    add its own table without copying the connection setup. A subclass sets
    :attr:`_TABLE` and exposes its domain operations as async methods that wrap
    one blocking helper (``_upsert``, ``_insert``, ``_fetch``, ``_fetch_all`` or
    ``_delete``) through the matching ``_save``, ``_add``, ``_load``,
    ``_load_all`` or ``_remove`` coroutine, or call ``_mutate`` through
    :func:`asyncio.to_thread` directly for a read-modify-write that must not lose
    a concurrent writer's change. Each of those runs the whole unit of work on
    one worker thread, so a subclass never touches ``self._conn`` from the event
    loop. The subclass serializes its domain object to a JSON-able ``dict`` and
    rehydrates it from one; the base stores neither.

    Args:
        path: Database file. The parent directory is created and the file is made
            owner-only (``0o600``) before WAL mode adds its side files.
    """

    _TABLE = "records"

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self._path), check_same_thread=False, isolation_level=None
        )
        # Regulatory records, some naming people: owner-only whatever the umask
        # says. Before WAL is switched on, so its side files inherit the mode.
        os.chmod(self._path, 0o600)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute(
            f"CREATE TABLE IF NOT EXISTS {self._TABLE} "
            "(id TEXT PRIMARY KEY, data TEXT NOT NULL);"
        )
        self._lock = RLock()

    # -- Blocking units of work (run on a worker thread) -------------------

    def _upsert(self, key: str, payload: dict[str, Any]) -> None:
        blob = json.dumps(payload, sort_keys=True, default=str)
        with self._lock:
            self._conn.execute(
                f"INSERT INTO {self._TABLE} (id, data) VALUES (?, ?) "  # noqa: S608  # nosec B608
                "ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (key, blob),
            )

    def _insert(self, key: str, payload: dict[str, Any]) -> None:
        """Store a record that may be written once and never replaced."""
        blob = json.dumps(payload, sort_keys=True, default=str)
        try:
            with self._lock:
                self._conn.execute(
                    f"INSERT INTO {self._TABLE} (id, data) VALUES (?, ?)",  # noqa: S608  # nosec B608
                    (key, blob),
                )
        except sqlite3.IntegrityError as exc:
            raise RecordExistsError(f"record already exists: {key}") from exc

    def _fetch[T](self, key: str, factory: Callable[[dict[str, Any]], T]) -> T | None:
        with self._lock:
            cur = self._conn.execute(
                f"SELECT data FROM {self._TABLE} WHERE id = ?",  # noqa: S608  # nosec B608
                (key,),
            )
            row = cur.fetchone()
        return factory(json.loads(row[0])) if row is not None else None

    def _fetch_all[T](self, factory: Callable[[dict[str, Any]], T]) -> list[T]:
        with self._lock:
            cur = self._conn.execute(
                f"SELECT data FROM {self._TABLE} ORDER BY id ASC"  # noqa: S608  # nosec B608
            )
            rows = cur.fetchall()
        return [factory(json.loads(r[0])) for r in rows]

    def _mutate[T, R](
        self,
        key: str,
        factory: Callable[[dict[str, Any]], T],
        dump: Callable[[T], dict[str, Any]],
        change: Callable[[T], R],
    ) -> tuple[T, R] | None:
        """Read one record, change it and write it back as one write transaction.

        A read in one statement and a write in another loses whatever a second
        writer stored in between: the later write puts back its own stale copy.
        ``BEGIN IMMEDIATE`` takes the write lock *before* the read, so the
        writers queue, in this process and across the workers sharing the file.
        Returns ``None`` when no record has ``key``; an exception from
        ``change`` rolls back and propagates.
        """
        out: tuple[T, R] | None = None
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    f"SELECT data FROM {self._TABLE} WHERE id = ?",  # noqa: S608  # nosec B608
                    (key,),
                ).fetchone()
                if row is not None:
                    record = factory(json.loads(row[0]))
                    result = change(record)
                    self._conn.execute(
                        f"UPDATE {self._TABLE} SET data = ? WHERE id = ?",  # noqa: S608  # nosec B608
                        (json.dumps(dump(record), sort_keys=True, default=str), key),
                    )
                    out = (record, result)
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")
        return out

    def _delete(self, key: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                f"DELETE FROM {self._TABLE} WHERE id = ?",  # noqa: S608  # nosec B608
                (key,),
            )
            return max(cur.rowcount, 0) > 0

    # -- Async surface: exactly one ``to_thread`` hop per operation ---------

    async def _save(self, key: str, payload: dict[str, Any]) -> None:
        await asyncio.to_thread(self._upsert, key, payload)

    async def _add(self, key: str, payload: dict[str, Any]) -> None:
        await asyncio.to_thread(self._insert, key, payload)

    async def _load[T](
        self, key: str, factory: Callable[[dict[str, Any]], T]
    ) -> T | None:
        return await asyncio.to_thread(self._fetch, key, factory)

    async def _load_all[T](self, factory: Callable[[dict[str, Any]], T]) -> list[T]:
        return await asyncio.to_thread(self._fetch_all, factory)

    async def _remove(self, key: str) -> bool:
        return await asyncio.to_thread(self._delete, key)

    def close(self) -> None:
        """Close the underlying connection. Never raises."""
        with self._lock:
            try:
                self._conn.close()
            except Exception:  # silent-ok: SQLite teardown; nothing left to recover
                pass


class SQLiteAiSystemStore(SQLiteJsonStore):
    """Durable implementation of the ``AiSystemStore`` protocol."""

    _TABLE = "ai_systems"

    async def save(self, system: AiSystem) -> None:
        await self._save(system.id, system.to_dict())

    async def get(self, system_id: str) -> AiSystem | None:
        return await self._load(system_id, AiSystem.from_dict)

    async def list_all(self) -> list[AiSystem]:
        return await self._load_all(AiSystem.from_dict)

    async def delete(self, system_id: str) -> bool:
        return await self._remove(system_id)


__all__ = [
    "RecordExistsError",
    "SQLiteAiSystemStore",
    "SQLiteJsonStore",
]
