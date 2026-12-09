"""The audit chain notices when records are missing from its end, or all of them.

``verify_chain`` anchored on the first surviving row's ``prev_hash``, so the
newest rows could be deleted, or the whole table wiped, and the trail still
verified ``ok`` (an empty table returned ``ok=True, checked=0``). A keyed
checkpoint kept in a second file next to the chain (record count, oldest and
newest sequence number, head hash) now says what the chain *should* hold, and
verification compares against it.

What this does **not** defend, and the tests do not pretend to: an attacker who
controls both files and the key can rewrite all of them consistently.
"""

from __future__ import annotations

import shutil
import sqlite3
import stat
import threading
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr

from baselith.core.config.audit import MIN_RETENTION_DAYS, reset_audit_config
from baselith.core.observability.audit import (
    AuditEvent,
    AuditEventType,
    reset_audit_logger,
)
from baselith.core.observability.audit_chain import SQLiteAuditSink

_KEY = SecretStr("checkpoint-test-key")


@pytest.fixture(autouse=True)
def _clean():
    reset_audit_config()
    reset_audit_logger()
    yield
    reset_audit_config()
    reset_audit_logger()


def _payload(action: str) -> dict:
    return AuditEvent(AuditEventType.CUSTOM, action=action).to_dict()


def _filled(path, n: int = 5, **kwargs) -> SQLiteAuditSink:
    sink = SQLiteAuditSink(path, hmac_key=_KEY, **kwargs)
    for i in range(n):
        sink._append(_payload(f"e{i}"))
    return sink


def _raw(path, sql: str, *params) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(sql, params)
    conn.commit()
    conn.close()


# --------------------------------------------------------------------------- #
# Truncation
# --------------------------------------------------------------------------- #


def test_an_untouched_chain_verifies_against_its_checkpoint(tmp_path) -> None:
    sink = _filled(tmp_path / "audit.db")
    try:
        result = sink.verify_chain()
        assert result.ok is True
        assert result.truncated is False
        assert result.checkpoint == {
            "count": 5,
            "min_seq": 1,
            "max_seq": 5,
            "head_hash": sink.head_hash(),
        }
        assert result.observed == result.checkpoint
    finally:
        sink.close()


def test_deleting_the_newest_rows_is_reported_as_truncation(tmp_path) -> None:
    sink = _filled(tmp_path / "audit.db")
    _raw(tmp_path / "audit.db", "DELETE FROM audit_log WHERE seq > 3")
    try:
        result = sink.verify_chain()
        assert result.ok is False
        assert result.truncated is True
        assert result.checkpoint is not None and result.checkpoint["count"] == 5
        assert result.observed is not None and result.observed["count"] == 3
        assert "5" in (result.reason or "") and "3" in (result.reason or "")
    finally:
        sink.close()


def test_wiping_the_table_is_a_failure_not_an_empty_success(tmp_path) -> None:
    sink = _filled(tmp_path / "audit.db")
    _raw(tmp_path / "audit.db", "DELETE FROM audit_log")
    try:
        result = sink.verify_chain()
        assert result.ok is False
        assert result.truncated is True
        assert result.checked == 0
        assert result.observed is not None and result.observed["count"] == 0
    finally:
        sink.close()


def test_deleting_the_oldest_rows_outside_a_purge_is_truncation(tmp_path) -> None:
    sink = _filled(tmp_path / "audit.db")
    _raw(tmp_path / "audit.db", "DELETE FROM audit_log WHERE seq <= 2")
    try:
        result = sink.verify_chain()
        assert result.ok is False
        assert result.truncated is True
    finally:
        sink.close()


def test_truncation_followed_by_new_appends_is_still_visible(tmp_path) -> None:
    """The chain re-links to the shortened head, so only the count gives it away."""
    sink = _filled(tmp_path / "audit.db")
    _raw(tmp_path / "audit.db", "DELETE FROM audit_log WHERE seq > 3")
    try:
        sink._append(_payload("after"))
        result = sink.verify_chain()
        assert result.ok is False
        assert result.truncated is True
    finally:
        sink.close()


def test_putting_back_an_older_copy_of_the_database_is_detected(tmp_path) -> None:
    path = tmp_path / "audit.db"
    sink = _filled(path, 3)
    sink.close()
    shutil.copy(path, tmp_path / "old-copy.db")
    sink = SQLiteAuditSink(path, hmac_key=_KEY)
    for i in range(3):
        sink._append(_payload(f"later{i}"))
    sink.close()
    shutil.copy(tmp_path / "old-copy.db", path)  # the restore

    restored = SQLiteAuditSink(path, hmac_key=_KEY)
    try:
        result = restored.verify_chain()
        assert result.ok is False
        assert result.truncated is True
    finally:
        restored.close()


def test_a_forged_head_is_not_accepted_at_the_checkpointed_position(tmp_path) -> None:
    sink = _filled(tmp_path / "audit.db")
    _raw(
        tmp_path / "audit.db",
        "UPDATE audit_log SET entry_hash = ? WHERE seq = 5",
        "f" * 64,
    )
    try:
        result = sink.verify_chain()
        assert result.ok is False
    finally:
        sink.close()


# --------------------------------------------------------------------------- #
# Legitimate changes
# --------------------------------------------------------------------------- #


def _age(sink: SQLiteAuditSink, where: str) -> None:
    stale = (datetime.now(UTC) - timedelta(days=400)).isoformat()
    sink._conn.execute(f"UPDATE audit_log SET timestamp = ? WHERE {where}", (stale,))


def test_a_retention_purge_updates_the_checkpoint_instead_of_looking_like_truncation(
    tmp_path,
) -> None:
    sink = _filled(tmp_path / "audit.db")
    try:
        _age(sink, "seq <= 2")
        assert sink.purge_older_than(MIN_RETENTION_DAYS) == 2
        result = sink.verify_chain()
        assert result.ok is True, result
        assert result.checkpoint is not None
        assert result.checkpoint["count"] == 3
        assert result.checkpoint["min_seq"] == 3
        sink._append(_payload("after"))
        assert sink.verify_chain().ok is True
    finally:
        sink.close()


def test_a_purge_that_empties_the_trail_leaves_it_verifiable(tmp_path) -> None:
    sink = _filled(tmp_path / "audit.db", 3)
    try:
        _age(sink, "1 = 1")
        assert sink.purge_older_than(MIN_RETENTION_DAYS) == 3
        empty = sink.verify_chain()
        assert empty.ok is True and empty.checked == 0
        sink._append(_payload("fresh"))
        again = sink.verify_chain()
        assert again.ok is True and again.checked == 1
    finally:
        sink.close()


def test_a_purge_that_removes_nothing_does_not_touch_the_checkpoint(tmp_path) -> None:
    sink = _filled(tmp_path / "audit.db")
    try:
        before = sink.verify_chain().checkpoint
        assert sink.purge_older_than(MIN_RETENTION_DAYS) == 0
        assert sink.verify_chain().checkpoint == before
    finally:
        sink.close()


def test_a_database_that_predates_the_checkpoint_keeps_verifying(tmp_path) -> None:
    path = tmp_path / "audit.db"
    sink = _filled(path)
    sink.close()
    (tmp_path / "audit.db.checkpoint").unlink()  # what an older release left

    reopened = SQLiteAuditSink(path, hmac_key=_KEY)
    try:
        first = reopened.verify_chain()
        assert first.ok is True and first.checked == 5
        # ... and the first verification wrote the baseline it was missing.
        assert first.checkpoint is None or first.checkpoint["count"] == 5
        _raw(path, "DELETE FROM audit_log WHERE seq > 3")
        assert reopened.verify_chain().truncated is True
    finally:
        reopened.close()


def test_an_old_database_is_seeded_by_the_first_append_too(tmp_path) -> None:
    path = tmp_path / "audit.db"
    sink = _filled(path)
    sink.close()
    (tmp_path / "audit.db.checkpoint").unlink()

    reopened = SQLiteAuditSink(path, hmac_key=_KEY)
    try:
        reopened._append(_payload("six"))
        result = reopened.verify_chain()
        assert result.ok is True
        assert result.checkpoint is not None and result.checkpoint["count"] == 6
    finally:
        reopened.close()


def test_a_chain_ahead_of_its_checkpoint_is_not_truncation(tmp_path) -> None:
    """A crash between the chain's commit and the checkpoint's leaves it behind."""
    path = tmp_path / "audit.db"
    sink = _filled(path, 3)
    try:
        ckpt = sqlite3.connect(str(tmp_path / "audit.db.checkpoint"))
        saved = ckpt.execute("SELECT * FROM chain_checkpoint").fetchall()
        ckpt.close()
        sink._append(_payload("ahead"))

        ckpt = sqlite3.connect(str(tmp_path / "audit.db.checkpoint"))
        ckpt.execute("DELETE FROM chain_checkpoint")
        ckpt.executemany(
            "INSERT INTO chain_checkpoint VALUES (?, ?, ?, ?, ?, ?)", saved
        )
        ckpt.commit()
        ckpt.close()

        result = sink.verify_chain()
        assert result.ok is True, result
        assert result.truncated is False
        assert result.checked == 4
    finally:
        sink.close()


# --------------------------------------------------------------------------- #
# The checkpoint itself
# --------------------------------------------------------------------------- #


def test_the_checkpoint_is_a_second_private_file(tmp_path) -> None:
    sink = _filled(tmp_path / "audit.db", 1)
    try:
        ckpt = tmp_path / "audit.db.checkpoint"
        assert ckpt.exists() and ckpt != tmp_path / "audit.db"
        assert stat.S_IMODE(ckpt.stat().st_mode) == 0o600
        assert sink.checkpoint_path == ckpt
    finally:
        sink.close()


def test_editing_the_checkpoint_fails_verification_under_a_key(tmp_path) -> None:
    """Lowering the recorded count to match a truncation does not make it pass."""
    sink = _filled(tmp_path / "audit.db")
    _raw(tmp_path / "audit.db", "DELETE FROM audit_log WHERE seq > 3")
    _raw(
        tmp_path / "audit.db.checkpoint",
        "UPDATE chain_checkpoint SET count = 3, max_seq = 3",
    )
    try:
        result = sink.verify_chain()
        assert result.ok is False
        assert "checkpoint" in (result.reason or "").lower()
    finally:
        sink.close()


def test_the_checkpoint_mac_depends_on_the_key(tmp_path) -> None:
    path = tmp_path / "audit.db"
    sink = _filled(path)
    sink.close()
    other = SQLiteAuditSink(path, hmac_key=SecretStr("a-different-key"))
    try:
        result = other.verify_chain()
        assert result.ok is False  # the chain itself already fails under another key
    finally:
        other.close()


def test_without_a_chain_there_is_no_checkpoint_file(tmp_path) -> None:
    sink = SQLiteAuditSink(tmp_path / "plain.db", hash_chain=False)
    try:
        sink._append(_payload("plain"))
        assert not (tmp_path / "plain.db.checkpoint").exists()
        assert sink.verify_chain().reason == "hash chain disabled"
    finally:
        sink.close()


def test_two_writers_keep_one_consistent_checkpoint(tmp_path) -> None:
    a = SQLiteAuditSink(tmp_path / "audit.db", hmac_key=_KEY)
    b = SQLiteAuditSink(tmp_path / "audit.db", hmac_key=_KEY)
    try:

        def _write(sink: SQLiteAuditSink, tag: str) -> None:
            for i in range(15):
                sink._append(_payload(f"{tag}{i}"))

        threads = [
            threading.Thread(target=_write, args=(a, "a")),
            threading.Thread(target=_write, args=(b, "b")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        result = a.verify_chain()
        assert result.ok is True, result
        assert result.checked == 30
        assert result.checkpoint is not None and result.checkpoint["count"] == 30
    finally:
        a.close()
        b.close()


# --------------------------------------------------------------------------- #
# Single-flight, cached verification
# --------------------------------------------------------------------------- #


def test_repeated_verification_of_an_unchanged_trail_hashes_it_once(
    tmp_path, monkeypatch
) -> None:
    from baselith.core.observability import audit_verify

    sink = _filled(tmp_path / "audit.db")
    walks: list[int] = []
    real = audit_verify.walk_chain

    def _counting(*args, **kwargs):
        walks.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(audit_verify, "walk_chain", _counting)
    try:
        first = sink.verify_chain()
        second = sink.verify_chain()
        assert walks == [1]
        assert first.to_dict() == second.to_dict()
    finally:
        sink.close()


def test_concurrent_verifications_share_one_walk(tmp_path, monkeypatch) -> None:
    from baselith.core.observability import audit_verify

    sink = _filled(tmp_path / "audit.db")
    walks: list[int] = []
    real = audit_verify.walk_chain
    gate = threading.Event()

    def _slow(*args, **kwargs):
        walks.append(1)
        gate.wait(timeout=5)
        return real(*args, **kwargs)

    monkeypatch.setattr(audit_verify, "walk_chain", _slow)
    results: list[bool] = []

    def _verify() -> None:
        results.append(sink.verify_chain().ok)

    threads = [threading.Thread(target=_verify) for _ in range(6)]
    try:
        for t in threads:
            t.start()
        gate.set()
        for t in threads:
            t.join(timeout=30)
        assert walks == [1]
        assert results == [True] * 6
    finally:
        sink.close()


def test_a_new_record_invalidates_the_cached_verdict(tmp_path, monkeypatch) -> None:
    from baselith.core.observability import audit_verify

    sink = _filled(tmp_path / "audit.db")
    walks: list[int] = []
    real = audit_verify.walk_chain
    monkeypatch.setattr(
        audit_verify,
        "walk_chain",
        lambda *a, **k: (walks.append(1), real(*a, **k))[1],
    )
    try:
        sink.verify_chain()
        sink._append(_payload("new"))
        assert sink.verify_chain().checked == 6
        assert walks == [1, 1]
    finally:
        sink.close()


def test_an_edit_that_keeps_head_and_count_is_not_hidden_by_the_cache(
    tmp_path,
) -> None:
    sink = _filled(tmp_path / "audit.db")
    try:
        assert sink.verify_chain().ok is True
        _raw(tmp_path / "audit.db", "UPDATE audit_log SET action = 'x' WHERE seq = 2")
        again = sink.verify_chain()
        assert again.ok is False
        assert again.broken_at == 2
    finally:
        sink.close()
