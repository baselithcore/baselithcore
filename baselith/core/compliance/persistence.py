"""Durable SQLite backends for the compliance subsystem.

The in-memory reference stores survive only for the process lifetime, which is
the wrong property for records an authority can ask to see years later: the AI
system registry, Annex IV technical documentation (retained 10 years under
Art. 18), Art. 27 FRIAs and the Art. 30 ROPA are all long-lived artefacts.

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

Seven of the stores below belong to artefacts that are leaving
``baselith.core.compliance`` in 1.7 — ``SQLiteTechnicalDocumentationStore``,
``SQLiteFriaStore``, ``SQLiteRopaStore``, ``SQLitePostMarketStore``,
``SQLiteRiskManagementStore``, ``SQLiteInstructionsStore`` and
``SQLiteDpiaStore``. Importing this module does not warn, because it is not a
package ``__init__``. ``RecordExistsError``, ``SQLiteJsonStore`` and
``SQLiteAiSystemStore`` stay.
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

from baselith.core.compliance.annex_iv import TechnicalDocumentation
from baselith.core.compliance.dpia import DataProtectionImpactAssessment
from baselith.core.compliance.fria import FundamentalRightsImpactAssessment
from baselith.core.compliance.instructions import InstructionsForUse
from baselith.core.compliance.post_market import PostMarketMonitoringPlan
from baselith.core.compliance.risk_management import RiskManagementSystem
from baselith.core.compliance.ropa import ProcessingActivity
from baselith.core.compliance.types import AiSystem


class RecordExistsError(ValueError):
    """An insert-only record already exists under that id."""


class SQLiteJsonStore:
    """Single-table ``(id TEXT PRIMARY KEY, data TEXT)`` JSON store over SQLite.

    The base of every durable store in this subsystem, public so a subclass can
    add its own table without copying the connection setup. A subclass sets
    :attr:`_TABLE` and exposes its domain operations as async methods that wrap
    one blocking helper (``_upsert``, ``_insert``, ``_fetch``, ``_fetch_all`` or
    ``_delete``) through the matching ``_save``, ``_add``, ``_load``,
    ``_load_all`` or ``_remove`` coroutine, or call ``_mutate`` through
    :func:`asyncio.to_thread` directly, as ``SQLitePostMarketStore.update`` does.
    Each of those runs the whole unit of work on one worker thread, so a subclass
    never touches ``self._conn`` from the event loop. The subclass serializes its
    domain object to a JSON-able ``dict`` and rehydrates it from one; the base
    stores neither.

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


class SQLiteTechnicalDocumentationStore(SQLiteJsonStore):
    """Durable store for Annex IV technical documentation."""

    _TABLE = "technical_documentation"

    async def save(self, document: TechnicalDocumentation) -> None:
        await self._save(document.id, document.to_dict())

    async def get(self, document_id: str) -> TechnicalDocumentation | None:
        return await self._load(document_id, TechnicalDocumentation.from_dict)

    async def list_all(self) -> list[TechnicalDocumentation]:
        return await self._load_all(TechnicalDocumentation.from_dict)

    async def delete(self, document_id: str) -> bool:
        return await self._remove(document_id)


class SQLiteFriaStore(SQLiteJsonStore):
    """Durable store for Art. 27 fundamental rights impact assessments."""

    _TABLE = "fria_assessments"

    async def save(self, assessment: FundamentalRightsImpactAssessment) -> None:
        await self._save(assessment.id, assessment.to_dict())

    async def get(self, assessment_id: str) -> FundamentalRightsImpactAssessment | None:
        return await self._load(
            assessment_id, FundamentalRightsImpactAssessment.from_dict
        )

    async def list_all(self) -> list[FundamentalRightsImpactAssessment]:
        return await self._load_all(FundamentalRightsImpactAssessment.from_dict)

    async def delete(self, assessment_id: str) -> bool:
        return await self._remove(assessment_id)


class SQLiteRopaStore(SQLiteJsonStore):
    """Durable store for the GDPR Art. 30 register of processing activities."""

    _TABLE = "processing_activities"

    async def save(self, activity: ProcessingActivity) -> None:
        await self._save(activity.id, activity.to_dict())

    async def get(self, activity_id: str) -> ProcessingActivity | None:
        return await self._load(activity_id, ProcessingActivity.from_dict)

    async def list_all(self) -> list[ProcessingActivity]:
        return await self._load_all(ProcessingActivity.from_dict)

    async def delete(self, activity_id: str) -> bool:
        return await self._remove(activity_id)


class SQLitePostMarketStore(SQLiteJsonStore):
    """Durable store for Art. 72 post-market monitoring plans.

    Observations travel inside the plan payload, so the collected-data history
    — the evidence that monitoring was *active* — survives a restart with it.
    """

    _TABLE = "post_market_plans"

    async def save(self, plan: PostMarketMonitoringPlan) -> None:
        await self._save(plan.id, plan.to_dict())

    async def get(self, plan_id: str) -> PostMarketMonitoringPlan | None:
        return await self._load(plan_id, PostMarketMonitoringPlan.from_dict)

    async def list_all(self) -> list[PostMarketMonitoringPlan]:
        return await self._load_all(PostMarketMonitoringPlan.from_dict)

    async def update[R](
        self, plan_id: str, change: Callable[[PostMarketMonitoringPlan], R]
    ) -> tuple[PostMarketMonitoringPlan, R] | None:
        """Apply ``change`` to the stored plan atomically (see ``_mutate``)."""
        return await asyncio.to_thread(
            self._mutate,
            plan_id,
            PostMarketMonitoringPlan.from_dict,
            PostMarketMonitoringPlan.to_dict,
            change,
        )

    async def delete(self, plan_id: str) -> bool:
        return await self._remove(plan_id)


class SQLiteRiskManagementStore(SQLiteJsonStore):
    """Durable store for Art. 9 risk management files."""

    _TABLE = "risk_management"

    async def save(self, file: RiskManagementSystem) -> None:
        await self._save(file.id, file.to_dict())

    async def get(self, file_id: str) -> RiskManagementSystem | None:
        return await self._load(file_id, RiskManagementSystem.from_dict)

    async def list_all(self) -> list[RiskManagementSystem]:
        return await self._load_all(RiskManagementSystem.from_dict)

    async def delete(self, file_id: str) -> bool:
        return await self._remove(file_id)


class SQLiteInstructionsStore(SQLiteJsonStore):
    """Durable store for Art. 13 instructions for use."""

    _TABLE = "instructions_for_use"

    async def save(self, instructions: InstructionsForUse) -> None:
        await self._save(instructions.id, instructions.to_dict())

    async def get(self, instructions_id: str) -> InstructionsForUse | None:
        return await self._load(instructions_id, InstructionsForUse.from_dict)

    async def list_all(self) -> list[InstructionsForUse]:
        return await self._load_all(InstructionsForUse.from_dict)

    async def delete(self, instructions_id: str) -> bool:
        return await self._remove(instructions_id)


class SQLiteDpiaStore(SQLiteJsonStore):
    """Durable store for GDPR Art. 35 data protection impact assessments."""

    _TABLE = "dpia_assessments"

    async def save(self, assessment: DataProtectionImpactAssessment) -> None:
        await self._save(assessment.id, assessment.to_dict())

    async def get(self, assessment_id: str) -> DataProtectionImpactAssessment | None:
        return await self._load(assessment_id, DataProtectionImpactAssessment.from_dict)

    async def list_all(self) -> list[DataProtectionImpactAssessment]:
        return await self._load_all(DataProtectionImpactAssessment.from_dict)

    async def delete(self, assessment_id: str) -> bool:
        return await self._remove(assessment_id)


__all__ = [
    "RecordExistsError",
    "SQLiteAiSystemStore",
    "SQLiteDpiaStore",
    "SQLiteFriaStore",
    "SQLiteInstructionsStore",
    "SQLiteJsonStore",
    "SQLitePostMarketStore",
    "SQLiteRiskManagementStore",
    "SQLiteRopaStore",
    "SQLiteTechnicalDocumentationStore",
]
