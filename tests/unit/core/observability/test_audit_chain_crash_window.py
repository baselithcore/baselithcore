"""A crash between the chain's commit and the checkpoint's is not truncation.

The checkpoint is published *after* the chain commits. When that publish is lost
(the process dies between the two commits, the checkpoint write errors, a power cut
takes the ``synchronous=NORMAL`` file's last commit) the chain is **ahead** of its
checkpoint. That state used to be accepted once and then made permanent: the next
append extended the stale stored numbers without looking at the chain, so the count
stayed one short for good and every verification after it said ``truncated``. A
purge whose publish was lost failed at once.

These tests pin the recovery, and, as importantly, that nothing it accepts lets a
real truncation through: every deletion the checkpoint caught before is still caught
when a lost publish, a later append or a purge receipt is part of the picture.
"""

from __future__ import annotations

import shutil
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from _audit_crash_support import (
    KEY,
    filled,
    payload,
    publish_lost,
    raw,
    stored_counts,
)

from baselith.core.config.audit import reset_audit_config
from baselith.core.observability.audit import reset_audit_logger
from baselith.core.observability.audit_chain import SQLiteAuditSink
from baselith.core.observability.audit_checkpoint import ChainCheckpointer


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    reset_audit_config()
    reset_audit_logger()
    yield
    reset_audit_config()
    reset_audit_logger()


def test_a_lost_append_publish_is_not_truncation(tmp_path: Path) -> None:
    sink = filled(tmp_path / "audit.db")
    try:
        with publish_lost():
            sink._append(payload("lost"))
        result = sink.verify_chain()
        assert result.ok is True, result
        assert result.truncated is False
        assert result.checked == 4
    finally:
        sink.close()


def test_appending_after_a_lost_publish_keeps_the_count_exact(tmp_path: Path) -> None:
    """The probe: 3 appends, one lost publish, one more. It said 5 held, 4 recorded."""
    path = tmp_path / "audit.db"
    sink = filled(path)
    try:
        with publish_lost():
            sink._append(payload("lost"))
        sink._append(payload("after"))
        result = sink.verify_chain()
        assert result.ok is True, result
        assert result.truncated is False
        assert result.checked == 5
        assert result.checkpoint == result.observed
        assert result.checkpoint is not None and result.checkpoint["count"] == 5
        assert stored_counts(path) == (5, 1, 5)
    finally:
        sink.close()


def test_several_lost_publishes_in_a_row_heal_on_the_next_good_one(
    tmp_path: Path,
) -> None:
    path = tmp_path / "audit.db"
    sink = filled(path)
    try:
        with publish_lost():
            for i in range(4):
                sink._append(payload(f"lost{i}"))
        sink._append(payload("good"))
        sink._append(payload("good2"))
        result = sink.verify_chain()
        assert result.ok is True, result
        assert result.checked == 9
        assert stored_counts(path) == (9, 1, 9)
    finally:
        sink.close()


def test_a_verification_moves_a_stale_checkpoint_forward(tmp_path: Path) -> None:
    path = tmp_path / "audit.db"
    sink = filled(path)
    try:
        with publish_lost():
            sink._append(payload("lost"))
        assert stored_counts(path) == (3, 1, 3)
        assert sink.verify_chain().ok is True
        assert stored_counts(path) == (4, 1, 4)
        assert sink.verify_chain().ok is True
    finally:
        sink.close()


def test_the_ordinary_append_does_not_scan_the_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recovery costs a count only when the chain is actually ahead."""
    sink = filled(tmp_path / "audit.db")

    def _forbidden(self: ChainCheckpointer) -> None:
        raise AssertionError("an in-step append must not re-derive the whole chain")

    monkeypatch.setattr(ChainCheckpointer, "observed_state", _forbidden)
    try:
        for i in range(10):
            sink._append(payload(f"more{i}"))
        assert sink.verify_chain().ok is True
    finally:
        sink.close()


def test_a_chain_shorter_than_its_checkpoint_still_fails(tmp_path: Path) -> None:
    path = tmp_path / "audit.db"
    sink = filled(path, 5)
    try:
        with publish_lost():
            sink._append(payload("lost"))
        raw(path, "DELETE FROM audit_log WHERE seq > 3")
        result = sink.verify_chain()
        assert result.ok is False
        assert result.truncated is True
    finally:
        sink.close()


def test_deleting_the_checkpointed_head_and_appending_is_not_hidden(
    tmp_path: Path,
) -> None:
    """Rows added after the deleted head must not be taken for a crash window."""
    path = tmp_path / "audit.db"
    sink = filled(path, 3)
    try:
        with publish_lost():
            sink._append(payload("lost"))  # chain 1..4, checkpoint still 1..3
        raw(path, "DELETE FROM audit_log WHERE seq >= 3")  # the head and the lost row
        sink._append(payload("hide-1"))
        sink._append(payload("hide-2"))
        result = sink.verify_chain()
        assert result.ok is False
        assert result.truncated is True
        assert stored_counts(path)[0] >= 3  # the evidence was not rewritten to fit
    finally:
        sink.close()


def test_deleting_a_middle_row_and_appending_is_not_hidden(tmp_path: Path) -> None:
    path = tmp_path / "audit.db"
    sink = filled(path, 5)
    try:
        with publish_lost():
            sink._append(payload("lost"))
        raw(path, "DELETE FROM audit_log WHERE seq = 3")
        sink._append(payload("hide"))
        result = sink.verify_chain()
        assert result.ok is False
    finally:
        sink.close()


def test_deleting_the_newest_row_then_appending_stays_truncation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "audit.db"
    sink = filled(path, 5)
    try:
        raw(path, "DELETE FROM audit_log WHERE seq = 5")
        sink._append(payload("hide"))
        sink._append(payload("hide-more"))
        result = sink.verify_chain()
        assert result.ok is False
        assert result.truncated is True
    finally:
        sink.close()


def test_a_record_that_does_not_link_to_the_head_is_not_taken_into_the_checkpoint(
    tmp_path: Path,
) -> None:
    """The checkpoint vouches only for records that hash-link from what it recorded."""
    path = tmp_path / "audit.db"
    sink = filled(path, 3)
    try:
        raw(
            path,
            "INSERT INTO audit_log (event_id, timestamp, event_type, success, "
            "details, prev_hash, entry_hash) VALUES ('forged', 't', 'custom', 1, "
            "'{}', ?, ?)",
            "f" * 64,
            "e" * 64,
        )
        sink._append(payload("after"))
        result = sink.verify_chain()
        assert result.ok is False
        assert result.broken_at == 4
        assert stored_counts(path)[0] == 4  # the forged row was not counted in
    finally:
        sink.close()


def test_a_rewritten_head_is_not_a_crash_window(tmp_path: Path) -> None:
    path = tmp_path / "audit.db"
    sink = filled(path, 3)
    try:
        with publish_lost():
            sink._append(payload("lost"))
        raw(path, "UPDATE audit_log SET entry_hash = ? WHERE seq = 3", "e" * 64)
        sink._append(payload("after"))
        result = sink.verify_chain()
        assert result.ok is False
    finally:
        sink.close()


def test_a_checkpoint_that_fails_its_tag_is_neither_trusted_nor_healed(
    tmp_path: Path,
) -> None:
    path = tmp_path / "audit.db"
    sink = filled(path, 3)
    try:
        with publish_lost():
            sink._append(payload("lost"))
        raw(
            path.with_name("audit.db.checkpoint"),
            "UPDATE chain_checkpoint SET mac = ?",
            "0" * 64,
        )
        sink._append(payload("after"))
        result = sink.verify_chain()
        assert result.ok is False
        assert "checkpoint" in (result.reason or "").lower()
        assert stored_counts(path) == (3, 1, 3)
    finally:
        sink.close()


def test_an_emptied_table_with_a_checkpoint_still_fails(tmp_path: Path) -> None:
    path = tmp_path / "audit.db"
    sink = filled(path, 3)
    try:
        with publish_lost():
            sink._append(payload("lost"))
        raw(path, "DELETE FROM audit_log")
        result = sink.verify_chain()
        assert result.ok is False
        assert result.truncated is True
        assert result.checked == 0
    finally:
        sink.close()


def test_a_restored_older_copy_still_fails_after_a_lost_publish(tmp_path: Path) -> None:

    path = tmp_path / "audit.db"
    sink = filled(path, 3)
    sink.close()
    shutil.copy(path, tmp_path / "old-copy.db")
    sink = SQLiteAuditSink(path, hmac_key=KEY)
    try:
        with publish_lost():
            sink._append(payload("lost"))
        sink._append(payload("later"))
    finally:
        sink.close()
    shutil.copy(tmp_path / "old-copy.db", path)
    restored = SQLiteAuditSink(path, hmac_key=KEY)
    try:
        result = restored.verify_chain()
        assert result.ok is False
        assert result.truncated is True
    finally:
        restored.close()


def test_writers_that_lose_publishes_leave_one_verifiable_trail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every third checkpoint update is dropped, from two sinks on one file."""
    real = ChainCheckpointer._publish
    tick = {"n": 0}
    gate = threading.Lock()

    def _flaky(self: ChainCheckpointer, new: Any) -> None:
        with gate:
            tick["n"] += 1
            drop = tick["n"] % 3 == 0
        if drop:
            assert self._store is not None
            self._store.rollback()
            return
        real(self, new)

    a = SQLiteAuditSink(tmp_path / "audit.db", hmac_key=KEY)
    b = SQLiteAuditSink(tmp_path / "audit.db", hmac_key=KEY)
    monkeypatch.setattr(ChainCheckpointer, "_publish", _flaky)
    try:

        def _write(sink: SQLiteAuditSink, tag: str) -> None:
            for i in range(15):
                sink._append(payload(f"{tag}{i}"))

        threads = [
            threading.Thread(target=_write, args=(a, "a")),
            threading.Thread(target=_write, args=(b, "b")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        monkeypatch.setattr(ChainCheckpointer, "_publish", real)
        a._append(payload("settle"))
        result = a.verify_chain()
        assert result.ok is True, result
        assert result.checked == 31
        assert result.checkpoint == result.observed
    finally:
        a.close()
        b.close()
