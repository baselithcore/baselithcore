"""Durable, tamper-evident audit sink.

:mod:`baselith.core.observability.audit` defines the event model and the fan-out logger;
this module supplies the sink that makes an audit trail *evidence* rather than
telemetry: records survive restarts, stay queryable, and are hash-chained so a
deletion or an edit inside the retention window is detectable after the fact.

Regulatory anchor — the EU AI Act requires automatically generated logs
(Art. 12) to be **kept for at least six months** by the provider (Art. 19) and
the deployer (Art. 26(6)); NIS2 Art. 21(2)(b) expects an evidence trail behind
each incident filing; GDPR Art. 5(2) requires being able to *demonstrate*
compliance. A log line that only ever reaches stdout satisfies none of them.

Storage is stdlib :mod:`sqlite3`, matching :mod:`baselith.core.incidents.persistence`:
zero new dependencies, no infrastructure, and a single-writer model that suits
append-only workloads. ``check_same_thread=False`` plus an internal
:class:`~threading.RLock` makes the connection safe to share across the event
loop and worker threads; writes are offloaded to the default executor so a
disk-bound append never blocks the request path.

**Tamper evidence.** Each row stores ``prev_hash`` (the predecessor's
``entry_hash``) and ``entry_hash = MAC(prev_hash || canonical_json(event))``.
Editing or removing a record inside the chain breaks every downstream link, and
:meth:`SQLiteAuditSink.verify_chain` reports the first broken sequence number.

``MAC`` is **HMAC-SHA256 under ``AUDIT_CHAIN_HMAC_KEY``** when one is
configured, and a plain SHA-256 otherwise. The difference is the whole point of
the chain: an unkeyed digest is reproducible by anyone holding the file, so an
attacker with write access simply recomputes every link and the trail verifies
again — it detects corruption and accidents, not adversaries. With a key the
database does not contain, forgery needs the key too. Deployments where the
trail is evidence should set ``AUDIT_CHAIN_REQUIRE_KEY=true`` so an unkeyed
sink refuses to start.

*Rotating or first enabling the key does not re-key existing rows.* Records
written under a different key (or none) fail verification from then on —
verification is strict by design, because retrying unkeyed on failure would
hand an attacker exactly the downgrade they want. Rotate at a chain boundary:
archive the current database with its verification report, then start a new
one.

Even keyed, this is *detection*, not prevention. Anchor the digest externally
(ship :meth:`SQLiteAuditSink.head_hash` to a WORM store or a separate SIEM)
when the threat model includes a compromised host.

**Truncation.** Links only point backwards, so deleting the newest records (or
wiping the table) leaves a chain that still verifies. A keyed checkpoint in a
second file next to the chain (``<db>.checkpoint``, see
:mod:`baselith.core.observability.audit_checkpoint`) records how many records
the chain holds and where its head is; ``verify_chain`` fails with
``truncated: true`` and both sets of numbers when the chain is shorter. It
protects against casual truncation and against restoring an old backup, not
against an attacker holding both files and the key. The checkpoint is published
after the chain commits, so a crash can leave the chain *ahead* of it; the next
append or verification re-derives it from the chain instead of extending the
stale numbers, and a chain that is merely ahead is never truncation.

**Retention.** Purging removes the chain's oldest links — always a contiguous
``seq`` prefix, never a middle link, even when timestamps are out of ``seq``
order. Verification treats the earliest *surviving* row's ``prev_hash`` as the
anchor, and the purge updates the checkpoint in the same locked section, so a
retention sweep is neither tampering nor truncation. The purge also writes an
authenticated *receipt* (:mod:`baselith.core.observability.audit_purge`) in the
transaction that deletes, so a purge whose checkpoint update was lost is told
apart from the oldest records being deleted by hand, which leaves none.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import RLock
from typing import Any

from pydantic import SecretStr, ValidationError

from baselith.core.config.audit import get_audit_config
from baselith.core.observability._audit_models import (
    AUDIT_COLUMNS,
    AuditQuery,
    ChainVerification,
)
from baselith.core.observability.audit import AuditEvent
from baselith.core.observability.audit_checkpoint import (
    CHECKPOINT_SUFFIX,
    AuditCheckpointStore,
    ChainCheckpointer,
)
from baselith.core.observability.audit_digest import (
    GENESIS_HASH,
    AuditChainKeyError,
    coerce_chain_key,
    compute_entry_hash,
    require_chain_key_from_env,
    storable_payload,
)
from baselith.core.observability.audit_purge import (
    PURGE_SCHEMA,
    PurgeReceipt,
    record_purge,
)
from baselith.core.observability.audit_verify import ChainVerifier
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

# Wait for another process's write lock (appends are single-row, so brief).
_BUSY_TIMEOUT_MS = 10_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id    TEXT    NOT NULL UNIQUE,
    timestamp   TEXT    NOT NULL,
    event_type  TEXT    NOT NULL,
    user_id     TEXT,
    tenant_id   TEXT,
    session_id  TEXT,
    resource    TEXT,
    action      TEXT,
    success     INTEGER NOT NULL,
    ip_address  TEXT,
    details     TEXT    NOT NULL,
    prev_hash   TEXT    NOT NULL,
    entry_hash  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_timestamp  ON audit_log (timestamp);
CREATE INDEX IF NOT EXISTS idx_audit_event_type ON audit_log (event_type);
CREATE INDEX IF NOT EXISTS idx_audit_user       ON audit_log (user_id);
CREATE INDEX IF NOT EXISTS idx_audit_tenant     ON audit_log (tenant_id);
"""

_COLUMNS = AUDIT_COLUMNS


class SQLiteAuditSink:
    """Append-only, hash-chained SQLite implementation of ``AuditSink``."""

    def __init__(
        self,
        path: str | Path,
        *,
        hash_chain: bool = True,
        max_detail_chars: int = 2000,
        hmac_key: SecretStr | str | bytes | None = None,
    ) -> None:
        """Open (or create) the audit database at ``path``.

        Args:
            path: SQLite file. Parent directories are created.
            hash_chain: Chain records together for tamper evidence.
            max_detail_chars: Truncation guard for caller-supplied details.
            hmac_key: Key for the HMAC-SHA256 chain. Omitted (the default)
                resolves ``AUDIT_CHAIN_HMAC_KEY`` from configuration, so the
                wiring in :mod:`baselith.core.observability.audit_setup` needs no
                changes; pass one explicitly in tests or embedding code.

        Raises:
            AuditChainKeyError: ``AUDIT_CHAIN_REQUIRE_KEY`` is set and no key
                could be resolved.
        """
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._hash_chain = hash_chain
        self._max_detail_chars = max_detail_chars
        self._hmac_key = self._resolve_key(hmac_key)
        self._conn = sqlite3.connect(
            str(self._path), check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        # The file holds user ids and client addresses: owner-only, whatever
        # the process umask says. chmod after connect, so the file exists.
        os.chmod(self._path, 0o600)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        # FULL, not NORMAL: an evidence sink must not lose a committed record
        # to a power cut. The extra fsync per append is the price of the claim.
        self._conn.execute("PRAGMA synchronous=FULL;")
        # Every worker process appends to this file: wait for its write lock.
        self._conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS};")
        self._conn.executescript(_SCHEMA)
        if hash_chain:
            self._conn.executescript(PURGE_SCHEMA)
        self._lock = RLock()
        # The second file (see the module docstring), only for a chained trail.
        self._checkpointer = ChainCheckpointer(
            self._conn,
            AuditCheckpointStore(
                self._path.with_name(self._path.name + CHECKPOINT_SUFFIX),
                self._hmac_key,
            )
            if hash_chain
            else None,
            self._head_hash_locked,
            self._hmac_key,
        )
        self._verifier = (
            ChainVerifier(
                path=self._path,
                checkpoint_path=self._path.with_name(
                    self._path.name + CHECKPOINT_SUFFIX
                ),
                key=self._hmac_key,
                busy_timeout_ms=_BUSY_TIMEOUT_MS,
            )
            if hash_chain
            else None
        )

    @property
    def checkpoint_path(self) -> Path | None:
        """The checkpoint file beside the chain, or ``None`` for an unchained trail."""
        store = self._checkpointer.store
        return store.path if store is not None else None

    def _resolve_key(self, hmac_key: SecretStr | str | bytes | None) -> bytes | None:
        """Resolve the chain key, enforcing ``AUDIT_CHAIN_REQUIRE_KEY``.

        The requirement must survive a *broken* configuration, not only a
        well-formed one. ``AuditConfig`` refuses to validate in exactly the
        state this guard exists for — required, no key — so a blanket
        ``except Exception`` around the config load would swallow the refusal
        and open the unkeyed chain the operator forbade. Hence: the validation
        error is re-raised as :class:`AuditChainKeyError`, and any *other*
        configuration failure still consults the environment directly before
        deciding it may run unkeyed.

        Raises:
            AuditChainKeyError: A keyed chain is required and none is available.
        """
        key = coerce_chain_key(hmac_key)
        require = False
        if key is None:
            try:
                config = get_audit_config()
                key = coerce_chain_key(config.chain_hmac_key)
                require = bool(config.chain_require_key)
            except ValidationError as exc:
                raise AuditChainKeyError(
                    "Audit configuration is invalid and AUDIT_CHAIN_HMAC_KEY "
                    f"could not be resolved; refusing to open the chain: {exc}"
                ) from exc
            except Exception as exc:  # configuration must not break the sink
                logger.debug("Audit chain key configuration unavailable: %s", exc)
                require = require_chain_key_from_env()
        if not self._hash_chain:
            return key
        if key is None:
            if require:
                raise AuditChainKeyError(
                    "AUDIT_CHAIN_REQUIRE_KEY is set but no AUDIT_CHAIN_HMAC_KEY "
                    "is configured; refusing to open an unkeyed audit chain."
                )
            logger.warning(
                "Audit hash chain running WITHOUT an HMAC key: set "
                "AUDIT_CHAIN_HMAC_KEY so the trail is tamper-evident against "
                "an attacker who can write to %s.",
                self._path,
            )
        return key

    # ------------------------------------------------------------------ write

    async def write(self, event: AuditEvent) -> None:
        """Append ``event`` to the trail without blocking the event loop."""
        payload = event.to_dict()
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._append, payload)

    def _append(self, payload: dict[str, Any]) -> None:
        """Insert one record, linking it to the current chain head.

        Read-head and insert happen inside one ``BEGIN IMMEDIATE`` transaction,
        so two writers can never derive the same ``prev_hash``. The in-process
        lock alone covered threads, not processes: every worker opens its own
        sink on the same file, and two of them reading one head forked the
        chain, which ``verify_chain`` then reported as tampering. The
        checkpoint's lock is taken first and its row rewritten after the commit
        (:class:`~baselith.core.observability.audit_checkpoint.ChainCheckpointer`).
        """
        # Hash what a read gives back, not what the caller happened to pass.
        payload = storable_payload(payload)
        payload["details"] = self._bounded_details(payload["details"])
        with self._lock, self._checkpointer.transaction() as txn:
            seq, entry_hash = self._insert_locked(payload)
            if txn.before is not None:
                txn.after = txn.before.after_append(seq, entry_hash)

    def _insert_locked(self, payload: dict[str, Any]) -> tuple[int, str]:
        """Link ``payload`` to the head and insert it; the caller holds the write lock.

        Returns:
            ``(seq, entry_hash)`` of the new record.
        """
        prev_hash = self._head_hash_locked()
        entry_hash = (
            compute_entry_hash(prev_hash, payload, self._hmac_key)
            if self._hash_chain
            else ""
        )
        cursor = self._conn.execute(
            "INSERT INTO audit_log (event_id, timestamp, event_type, user_id, "
            "tenant_id, session_id, resource, action, success, ip_address, "
            "details, prev_hash, entry_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                payload["event_id"],
                payload["timestamp"],
                payload["event_type"],
                payload.get("user_id"),
                payload.get("tenant_id"),
                payload.get("session_id"),
                payload.get("resource"),
                payload.get("action"),
                1 if payload.get("success", True) else 0,
                payload.get("ip_address"),
                json.dumps(payload["details"], sort_keys=True, default=str),
                prev_hash,
                entry_hash,
            ),
        )
        return int(cursor.lastrowid or 0), entry_hash

    def _bounded_details(self, details: dict[str, Any]) -> dict[str, Any]:
        """Cap caller-supplied details so one record cannot grow unbounded.

        Truncation happens *before* hashing, so the digest always covers
        exactly the bytes that were stored.
        """
        blob = json.dumps(details, sort_keys=True, default=str)
        if len(blob) <= self._max_detail_chars:
            return details
        return {"_truncated": True, "preview": blob[: self._max_detail_chars]}

    # ------------------------------------------------------------------- read

    def _head_hash_locked(self) -> str:
        cur = self._conn.execute(
            "SELECT entry_hash FROM audit_log ORDER BY seq DESC LIMIT 1"
        )
        row = cur.fetchone()
        if row is None or not row["entry_hash"]:
            return GENESIS_HASH
        return str(row["entry_hash"])

    def head_hash(self) -> str:
        """Current chain head — the digest to anchor in an external store."""
        with self._lock:
            return self._head_hash_locked()

    def count(self) -> int:
        """Number of records currently retained."""
        with self._lock:
            cur = self._conn.execute("SELECT COUNT(*) AS n FROM audit_log")
            return int(cur.fetchone()["n"])

    def query(self, spec: AuditQuery | None = None) -> list[dict[str, Any]]:
        """Return matching records, newest first (oldest first with ``ascending``)."""
        spec = spec or AuditQuery()
        where, params = spec.where()
        direction = "ASC" if spec.ascending else "DESC"
        sql = (
            f"SELECT {_COLUMNS} FROM audit_log{where} "  # noqa: S608  # nosec B608 - fixed columns, fixed direction
            f"ORDER BY seq {direction} LIMIT ? OFFSET ?"
        )
        with self._lock:
            cur = self._conn.execute(sql, [*params, *spec.page()])
            rows = cur.fetchall()
        return [self._row_to_dict(row) for row in rows]

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        record = dict(row)
        record["success"] = bool(record["success"])
        record["details"] = json.loads(record["details"])
        return record

    # ----------------------------------------------------------- verification

    def verify_chain(self) -> ChainVerification:
        """Recompute every link, then compare the chain with its checkpoint.

        Reports the first broken link, and ``truncated`` when records are
        missing that the checkpoint recorded. The earliest surviving row's
        ``prev_hash`` is the anchor, so a retention purge is never reported as
        tampering. Single-flight and cached while the trail is unchanged
        (:class:`~baselith.core.observability.audit_verify.VerificationCache`).
        """
        if self._verifier is None:
            return ChainVerification(
                ok=True,
                checked=0,
                reason="hash chain disabled",
                anchor_hash="",
                head_hash="",
            )
        return self._verifier.verify()

    # -------------------------------------------------------------- retention

    def purge_older_than(self, days: int) -> int:
        """Delete the expired *prefix* of the chain; returns how many were removed.

        The chain links by ``seq``, but timestamps are not monotonic in ``seq``:
        an event is stamped before its worker wins the write lock, and worker
        clocks drift. Deleting ``WHERE timestamp < cutoff`` could therefore
        remove a link from the middle of the chain, which ``verify_chain``
        would report as tampering forever after. Only the contiguous run of
        rows *below the first unexpired one* is removed; an expired row that
        follows a fresh one is retained until the prefix catches up (kept
        longer, never shorter, than the horizon). Boundary read and delete run
        in one ``BEGIN IMMEDIATE`` transaction, so a concurrent append cannot
        slip between them.

        ``days <= 0`` is a no-op (retain forever). Never call this with a
        horizon below the statutory floor for a deployment in scope of the AI
        Act — see :data:`baselith.core.config.audit.MIN_RETENTION_DAYS`.
        """
        if days <= 0:
            return 0
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        with self._lock, self._checkpointer.transaction() as txn:
            row = self._conn.execute(
                "SELECT MIN(seq) AS boundary FROM audit_log WHERE timestamp >= ?",
                (cutoff,),
            ).fetchone()
            boundary = row["boundary"] if row is not None else None
            if boundary is None:
                # Every surviving record is expired: the whole trail goes.
                cur = self._conn.execute("DELETE FROM audit_log")
            else:
                cur = self._conn.execute(
                    "DELETE FROM audit_log WHERE seq < ?", (int(boundary),)
                )
            removed = max(cur.rowcount, 0)
            # Nothing removed: the checkpoint already says what the chain holds.
            if txn.before is not None and removed:
                txn.after = txn.before.after_purge(
                    removed, None if boundary is None else int(boundary)
                )
                if boundary is not None:
                    self._write_purge_receipt(
                        txn.before.min_seq, int(boundary), removed
                    )
            return removed

    def _write_purge_receipt(self, from_seq: int, boundary: int, removed: int) -> None:
        """Leave the evidence that this purge, not a deletion, moved the chain's start.

        Written inside the purge's own transaction, so it commits with the
        ``DELETE`` or not at all. A purge that took *every* record has no
        surviving record to anchor one to and leaves none.
        """
        row = self._conn.execute(
            "SELECT prev_hash FROM audit_log WHERE seq = ?", (boundary,)
        ).fetchone()
        if row is not None:
            receipt = PurgeReceipt.issue(
                from_seq, boundary, removed, str(row["prev_hash"]), self._hmac_key
            )
            record_purge(self._conn, receipt)

    def close(self) -> None:
        """Close the underlying connections. Never raises."""
        with self._lock:
            if self._checkpointer.store is not None:
                self._checkpointer.store.close()
            try:
                self._conn.close()
            except Exception:  # close must never raise
                logger.debug("Audit chain connection close failed", exc_info=True)


__all__ = [
    "GENESIS_HASH",
    "AuditChainKeyError",
    "require_chain_key_from_env",
    "AuditQuery",
    "ChainVerification",
    "SQLiteAuditSink",
    "coerce_chain_key",
    "compute_entry_hash",
]
