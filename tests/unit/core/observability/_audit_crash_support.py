"""Shared fixtures-as-functions for the audit chain's crash-recovery tests."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from baselith.core.observability.audit import AuditEvent, AuditEventType
from baselith.core.observability.audit_chain import SQLiteAuditSink
from baselith.core.observability.audit_checkpoint import ChainCheckpointer

KEY = SecretStr("crash-window-key")


def payload(action: str) -> dict[str, Any]:
    return AuditEvent(AuditEventType.CUSTOM, action=action).to_dict()


def filled(path: Path, n: int = 3) -> SQLiteAuditSink:
    sink = SQLiteAuditSink(path, hmac_key=KEY)
    for i in range(n):
        sink._append(payload(f"e{i}"))
    return sink


def raw(path: Path | str, sql: str, *params: Any) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def stored_counts(path: Path) -> tuple[int, int, int]:
    """``(count, min_seq, max_seq)`` as the checkpoint file holds them."""
    conn = sqlite3.connect(str(path) + ".checkpoint")
    try:
        row = conn.execute(
            "SELECT count, min_seq, max_seq FROM chain_checkpoint"
        ).fetchone()
    finally:
        conn.close()
    return int(row[0]), int(row[1]), int(row[2])


@contextmanager
def publish_lost() -> Iterator[None]:
    """Whatever the block commits to the chain, its checkpoint update never lands."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            ChainCheckpointer,
            "_publish",
            lambda self, new: self._store.rollback(),  # type: ignore[union-attr]
        )
        yield


def age(sink: SQLiteAuditSink, where: str) -> None:
    stale = (datetime.now(UTC) - timedelta(days=400)).isoformat()
    sink._conn.execute(f"UPDATE audit_log SET timestamp = ? WHERE {where}", (stale,))


def two_ages(path: Path, old: int = 3, fresh: int = 3) -> SQLiteAuditSink:
    sink = filled(path, old + fresh)
    age(sink, f"seq <= {old}")
    return sink
