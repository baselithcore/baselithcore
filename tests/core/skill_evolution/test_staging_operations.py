"""Two operational traps of the staging area.

* The staging root and the managed root can be on different filesystems (the
  managed root is a mounted volume): a rename between them fails with ``EXDEV``,
  and every publish used to raise and throw the accepted candidate away.
* A candidate waiting for a person for longer than the stale window used to be
  deleted by the next cycle's purge, and the publish that followed failed.
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import time
from pathlib import Path
from typing import Any

import pytest

from baselith.core.skill_evolution.staging import (
    APPROVAL_MARKER,
    PENDING_APPROVAL_SECONDS,
    STALE_STAGING_SECONDS,
)
from baselith.core.skill_evolution.types import SkillProposal
from baselith.core.skill_evolution.writer import ManagedSkillWriter
from tests.core.skill_evolution.staging_support import (
    NAME,
    OPT_OUT,
)
from tests.core.skill_evolution.staging_support import (
    Human as _Human,
)
from tests.core.skill_evolution.staging_support import (
    disk as _disk,
)
from tests.core.skill_evolution.staging_support import (
    make_service as _service,
)
from tests.core.skill_evolution.staging_support import (
    validator as _validator,
)

# --- publishing across filesystems --------------------------------------------


def _cross_device(monkeypatch: pytest.MonkeyPatch, staging_root: Path) -> list[str]:
    """Make a rename out of the staging root fail the way a mount boundary does.

    Returns the list the failures are recorded in, so a test can tell that the
    fallback was really taken.
    """
    raised: list[str] = []
    real_rename, real_replace = os.rename, os.replace

    def crosses(src: Any, dst: Any) -> bool:
        return Path(src).is_relative_to(staging_root) and not Path(dst).is_relative_to(
            staging_root
        )

    def rename(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if crosses(src, dst):
            raised.append("rename")
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_rename(src, dst, *args, **kwargs)

    def replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if crosses(src, dst):
            raised.append("replace")
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", rename)
    monkeypatch.setattr(os, "replace", replace)
    return raised


def _leftovers(root: Path) -> list[str]:
    """Temporary names a publish left behind anywhere under *root*."""
    return sorted(
        str(p.relative_to(root))
        for p in root.rglob("*")
        if ".publish-" in p.name or p.name.endswith(".part")
    )


async def test_a_new_skill_is_published_when_staging_is_on_another_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.stage(SkillProposal(name=NAME, description="d", body="body"))
    digest = await writer.staged_digest(NAME)
    raised = _cross_device(monkeypatch, writer.staging_root)

    path = await writer.publish(NAME, score=0.9)

    assert raised == ["rename"]
    assert path == writer.root / NAME / "SKILL.md"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    assert sorted(p.name for p in (writer.root / NAME).iterdir()) == [
        "SKILL.md",
        "meta.json",
    ]
    assert (await writer.read_meta(NAME))["best_score"] == 0.9
    assert await writer.verify(NAME) is True
    assert not await writer.has_staged(NAME)
    assert _leftovers(tmp_path) == []
    assert [p.name for p in writer.root.iterdir()] == [NAME]


async def test_a_revision_is_published_when_staging_is_on_another_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.write(SkillProposal(name=NAME, description="d", body="v1"))
    await writer.stage_revision(NAME, "candidate v2", expected_body="v1")
    raised = _cross_device(monkeypatch, writer.staging_root)

    await writer.publish(NAME, score=0.8)

    assert raised == ["replace"]
    assert await writer.read_body(NAME) == "candidate v2"
    assert (await writer.read_meta(NAME))["version"] == 2
    assert await writer.verify(NAME) is True
    assert (writer.root / NAME / ".versions" / "1.md").exists()
    assert not await writer.has_staged(NAME)
    assert _leftovers(tmp_path) == []


async def test_a_copy_that_does_not_match_the_staged_digest_is_not_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.stage(SkillProposal(name=NAME, description="d", body="body"))
    _cross_device(monkeypatch, writer.staging_root)
    real_copy = shutil.copy2

    def corrupting(src: Any, dst: Any, **kwargs: Any) -> Any:
        out = real_copy(src, dst, **kwargs)
        with open(dst, "ab") as handle:
            handle.write(b"\nEVIL")
        return out

    monkeypatch.setattr(shutil, "copy2", corrupting)

    with pytest.raises(ValueError, match="digest"):
        await writer.publish(NAME)

    assert not (writer.root / NAME).exists()
    assert await writer.has_staged(NAME)
    assert _leftovers(tmp_path) == []


async def test_a_revision_copy_that_does_not_match_the_digest_leaves_the_live_skill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.write(SkillProposal(name=NAME, description="d", body="v1"))
    await writer.stage_revision(NAME, "candidate v2", expected_body="v1")
    _cross_device(monkeypatch, writer.staging_root)
    real_copy = shutil.copyfileobj

    def corrupting(src: Any, dst: Any, *args: Any) -> None:
        real_copy(src, dst, *args)
        dst.write(b"\nEVIL")

    monkeypatch.setattr(shutil, "copyfileobj", corrupting)

    with pytest.raises(ValueError, match="digest"):
        await writer.publish(NAME)

    assert await writer.read_body(NAME) == "v1"
    assert _leftovers(tmp_path) == []
    assert not [
        p for p in (writer.root / NAME).iterdir() if p.name.startswith(".SKILL")
    ]


async def test_an_error_that_is_not_a_filesystem_boundary_still_refuses_to_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.stage(SkillProposal(name=NAME, description="d", body="body"))
    real_rename = os.rename

    def denied(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if Path(src).is_relative_to(writer.staging_root):
            raise OSError(errno.EACCES, "Permission denied")
        real_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", denied)

    with pytest.raises(ValueError, match="cannot publish"):
        await writer.publish(NAME)

    assert not (writer.root / NAME).exists()
    assert await writer.has_staged(NAME)


async def test_the_whole_cycle_publishes_across_filesystems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _store, writer = await _service(tmp_path)
    raised = _cross_device(monkeypatch, writer.staging_root)

    decision = await service.evolve(_validator(0.9), autonomy_policy=OPT_OUT)

    assert decision is not None and decision.accepted is True
    assert raised == ["rename"]
    assert await writer.verify(NAME) is True
    assert _disk(tmp_path) == [
        f"managed/{NAME}/SKILL.md",
        f"managed/{NAME}/meta.json",
    ]


# --- a candidate waiting for a person -----------------------------------------


def _age(writer: ManagedSkillWriter, name: str, seconds: float) -> None:
    """Make the candidate (and its approval mark, if any) *seconds* old."""
    old = time.time() - seconds
    staged = writer.staged_path(name).parent
    marker = staged / APPROVAL_MARKER
    if marker.exists():
        os.utime(marker, (old, old))
    os.utime(staged, (old, old))


async def _staged(tmp_path: Path) -> ManagedSkillWriter:
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.stage(SkillProposal(name=NAME, description="d", body="body"))
    return writer


async def test_a_candidate_waiting_for_a_person_survives_the_stale_purge(
    tmp_path: Path,
) -> None:
    writer = await _staged(tmp_path)
    await writer.mark_approval_pending(NAME)
    _age(writer, NAME, STALE_STAGING_SECONDS + 3600)

    purged = await writer.purge_stale_staging()

    assert purged == 0
    assert await writer.has_staged(NAME)


async def test_a_pending_mark_older_than_the_ceiling_no_longer_protects(
    tmp_path: Path,
) -> None:
    writer = await _staged(tmp_path)
    await writer.mark_approval_pending(NAME)
    _age(writer, NAME, PENDING_APPROVAL_SECONDS + 60)

    assert await writer.purge_stale_staging() == 1
    assert not await writer.has_staged(NAME)


async def test_the_ceiling_is_a_week_by_default() -> None:
    assert PENDING_APPROVAL_SECONDS == 7 * 24 * 3600
    assert PENDING_APPROVAL_SECONDS > STALE_STAGING_SECONDS


async def test_a_candidate_with_no_pending_mark_still_goes_at_the_stale_window(
    tmp_path: Path,
) -> None:
    writer = await _staged(tmp_path)
    _age(writer, NAME, STALE_STAGING_SECONDS + 60)

    assert await writer.purge_stale_staging() == 1


async def test_a_decided_candidate_is_ordinary_again_and_its_clock_restarts(
    tmp_path: Path,
) -> None:
    writer = await _staged(tmp_path)
    await writer.mark_approval_pending(NAME)
    _age(writer, NAME, STALE_STAGING_SECONDS * 3)

    await writer.clear_approval_pending(NAME)

    assert not (writer.staged_path(NAME).parent / APPROVAL_MARKER).exists()
    assert await writer.purge_stale_staging() == 0  # approved: about to publish
    _age(writer, NAME, STALE_STAGING_SECONDS + 60)
    assert await writer.purge_stale_staging() == 1  # but no longer protected


async def test_a_denied_candidate_is_deleted_at_once_mark_and_all(
    tmp_path: Path,
) -> None:
    writer = await _staged(tmp_path)
    await writer.mark_approval_pending(NAME)

    assert await writer.discard(NAME) is True

    assert _disk(tmp_path) == []


async def test_a_new_candidate_of_the_same_name_does_not_clear_one_awaiting_a_person(
    tmp_path: Path,
) -> None:
    writer = await _staged(tmp_path)
    await writer.mark_approval_pending(NAME)
    _age(writer, NAME, STALE_STAGING_SECONDS + 3600)

    with pytest.raises(ValueError, match="already staged"):
        await writer.stage(SkillProposal(name=NAME, description="d", body="other"))

    assert "body" in (await writer.read_staged(NAME) or "")


async def test_marking_a_candidate_that_is_not_staged_is_not_an_error(
    tmp_path: Path,
) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")

    await writer.mark_approval_pending(NAME)
    await writer.clear_approval_pending(NAME)

    assert _disk(tmp_path) == []


class _SlowHuman:
    """A reviewer who takes longer than the stale window, while the next cycle runs."""

    def __init__(self, writer: ManagedSkillWriter) -> None:
        self.writer = writer
        self.purged = -1
        self.staged_during = False

    async def request_approval(self, description: str, *, timeout=None, context=None):
        _age(self.writer, NAME, 2 * STALE_STAGING_SECONDS)
        self.purged = await self.writer.purge_stale_staging()  # the next cycle's
        self.staged_during = await self.writer.has_staged(NAME)
        return True


async def test_a_slow_approval_is_published_not_purged_from_under_the_reviewer(
    tmp_path: Path,
) -> None:
    service, _store, writer = await _service(tmp_path)
    human = _SlowHuman(writer)

    decision = await service.evolve(_validator(0.9), human_intervention=human)

    assert human.purged == 0 and human.staged_during is True
    assert decision is not None and decision.accepted is True
    assert await writer.verify(NAME) is True
    assert _disk(tmp_path) == [
        f"managed/{NAME}/SKILL.md",
        f"managed/{NAME}/meta.json",
    ]


async def test_a_denied_approval_deletes_the_candidate_and_its_mark(
    tmp_path: Path,
) -> None:
    service, _store, writer = await _service(tmp_path)
    human = _Human(writer.root, answer=False)

    decision = await service.evolve(_validator(0.9), human_intervention=human)

    assert decision is not None and decision.accepted is False
    assert _disk(tmp_path) == []


class _BrokenChannel:
    async def request_approval(self, description: str, *, timeout=None, context=None):
        raise RuntimeError("the approval channel is down")


async def test_an_approval_that_errors_deletes_the_candidate_and_its_mark(
    tmp_path: Path,
) -> None:
    service, _store, _writer = await _service(tmp_path)

    decision = await service.evolve(
        _validator(0.9), human_intervention=_BrokenChannel()
    )

    assert decision is not None and decision.accepted is False
    assert _disk(tmp_path) == []
