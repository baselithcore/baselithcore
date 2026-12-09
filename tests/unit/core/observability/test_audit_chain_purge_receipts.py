"""A purge whose checkpoint update was lost is a crash; deleting the oldest rows is not.

``purge_older_than`` commits the chain's ``DELETE`` and only then publishes the new
checkpoint. When that publish is lost the chain starts later than the checkpoint says,
which is exactly what an attacker leaves who deletes the oldest records. The two are
told apart by the authenticated receipt a purge writes in the same transaction as its
``DELETE``: these tests pin that a lost purge verifies, and that a raw deletion, an
edited or removed receipt and a receipt borrowed from an earlier purge still do not.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from _audit_crash_support import (
    age,
    filled,
    payload,
    publish_lost,
    raw,
    stored_counts,
    two_ages,
)

from baselith.core.config.audit import MIN_RETENTION_DAYS, reset_audit_config
from baselith.core.observability.audit import reset_audit_logger


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    reset_audit_config()
    reset_audit_logger()
    yield
    reset_audit_config()
    reset_audit_logger()


def test_a_purge_after_a_lost_append_publish_counts_the_rows_it_never_saw(
    tmp_path: Path,
) -> None:
    path = tmp_path / "audit.db"
    sink = filled(path)
    try:
        with publish_lost():
            sink._append(payload("lost"))
        age(sink, "seq <= 2")
        assert sink.purge_older_than(MIN_RETENTION_DAYS) == 2
        result = sink.verify_chain()
        assert result.ok is True, result
        assert stored_counts(path) == (2, 3, 4)
    finally:
        sink.close()


def test_a_lost_purge_publish_verifies_ok(tmp_path: Path) -> None:
    """The probe: 3 purged, then ``truncated`` ("holds 3 from seq 4 ... recorded 6")."""
    sink = two_ages(tmp_path / "audit.db")
    try:
        with publish_lost():
            assert sink.purge_older_than(MIN_RETENTION_DAYS) == 3
        result = sink.verify_chain()
        assert result.ok is True, result
        assert result.truncated is False
        assert result.checked == 3
    finally:
        sink.close()


def test_an_append_after_a_lost_purge_publish_moves_the_checkpoint_forward(
    tmp_path: Path,
) -> None:
    path = tmp_path / "audit.db"
    sink = two_ages(path)
    try:
        with publish_lost():
            assert sink.purge_older_than(MIN_RETENTION_DAYS) == 3
        sink._append(payload("after"))
        result = sink.verify_chain()
        assert result.ok is True, result
        assert result.checkpoint == result.observed
        assert stored_counts(path) == (4, 4, 7)
    finally:
        sink.close()


def test_a_verification_moves_a_checkpoint_past_a_lost_purge(tmp_path: Path) -> None:
    path = tmp_path / "audit.db"
    sink = two_ages(path)
    try:
        with publish_lost():
            sink.purge_older_than(MIN_RETENTION_DAYS)
        assert stored_counts(path) == (6, 1, 6)
        assert sink.verify_chain().ok is True
        assert stored_counts(path) == (3, 4, 6)
    finally:
        sink.close()


def test_two_lost_purge_publishes_in_a_row_are_both_accounted_for(
    tmp_path: Path,
) -> None:
    path = tmp_path / "audit.db"
    sink = two_ages(path, old=2, fresh=4)
    try:
        with publish_lost():
            assert sink.purge_older_than(MIN_RETENTION_DAYS) == 2
            age(sink, "seq <= 4")
            assert sink.purge_older_than(MIN_RETENTION_DAYS) == 2
        assert stored_counts(path) == (6, 1, 6)
        result = sink.verify_chain()
        assert result.ok is True, result
        assert result.checked == 2
        sink._append(payload("after"))
        assert sink.verify_chain().ok is True
        assert stored_counts(path) == (3, 5, 7)
    finally:
        sink.close()


def test_a_purge_and_an_append_both_lost_still_verify(tmp_path: Path) -> None:
    sink = two_ages(tmp_path / "audit.db")
    try:
        with publish_lost():
            assert sink.purge_older_than(MIN_RETENTION_DAYS) == 3
            sink._append(payload("after"))
        result = sink.verify_chain()
        assert result.ok is True, result
        assert result.checked == 4
    finally:
        sink.close()


def test_the_oldest_rows_deleted_outside_a_purge_stay_truncation_after_an_append(
    tmp_path: Path,
) -> None:
    """No receipt, no excuse: an append must not launder the missing prefix."""
    path = tmp_path / "audit.db"
    sink = filled(path, 5)
    try:
        raw(path, "DELETE FROM audit_log WHERE seq <= 2")
        sink._append(payload("after"))
        result = sink.verify_chain()
        assert result.ok is False
        assert result.truncated is True
    finally:
        sink.close()


def test_the_oldest_rows_deleted_while_a_publish_was_lost_stay_truncation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "audit.db"
    sink = filled(path, 5)
    try:
        with publish_lost():
            sink._append(payload("lost"))
        raw(path, "DELETE FROM audit_log WHERE seq <= 2")
        assert sink.verify_chain().truncated is True
        sink._append(payload("after"))
        assert sink.verify_chain().truncated is True
    finally:
        sink.close()


def test_a_purge_receipt_cannot_excuse_a_later_deletion(tmp_path: Path) -> None:
    """A published purge leaves its receipt behind; it covers that purge only."""
    path = tmp_path / "audit.db"
    sink = two_ages(path, old=2, fresh=4)
    try:
        assert sink.purge_older_than(MIN_RETENTION_DAYS) == 2
        assert sink.verify_chain().ok is True
        raw(path, "DELETE FROM audit_log WHERE seq <= 4")  # not a purge
        result = sink.verify_chain()
        assert result.ok is False
        assert result.truncated is True
    finally:
        sink.close()


@pytest.mark.parametrize(
    "tamper",
    [
        "UPDATE audit_purge SET mac = '" + "0" * 64 + "'",
        "UPDATE audit_purge SET removed = removed + 1",
        "UPDATE audit_purge SET anchor = '" + "a" * 64 + "'",
        "UPDATE audit_purge SET boundary = boundary + 1",
        "DELETE FROM audit_purge",
    ],
)
def test_a_lost_purge_needs_its_authentic_receipt(tmp_path: Path, tamper: str) -> None:
    path = tmp_path / "audit.db"
    sink = two_ages(path)
    try:
        with publish_lost():
            assert sink.purge_older_than(MIN_RETENTION_DAYS) == 3
        raw(path, tamper)
        result = sink.verify_chain()
        assert result.ok is False
        assert result.truncated is True
        sink._append(payload("after"))
        assert sink.verify_chain().truncated is True
    finally:
        sink.close()


def test_a_purge_that_removed_everything_and_lost_its_publish_is_reported_as_a_wipe(
    tmp_path: Path,
) -> None:
    """The one lost-publish state this does not forgive: it looks exactly like a wipe."""
    path = tmp_path / "audit.db"
    sink = filled(path, 3)
    try:
        age(sink, "1 = 1")
        with publish_lost():
            assert sink.purge_older_than(MIN_RETENTION_DAYS) == 3
        result = sink.verify_chain()
        assert result.ok is False
        assert result.truncated is True
    finally:
        sink.close()
