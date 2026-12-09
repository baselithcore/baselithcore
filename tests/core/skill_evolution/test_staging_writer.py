"""Revisions and the writer's contract for staged candidates."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from baselith.core.skill_evolution.gating import SkillGate
from baselith.core.skill_evolution.staging import STALE_STAGING_SECONDS
from baselith.core.skill_evolution.types import SkillProposal
from baselith.core.skill_evolution.writer import ManagedSkillWriter
from tests.core.skill_evolution.staging_support import (
    NAME,
    SKILL,
)
from tests.core.skill_evolution.staging_support import (
    make_service as _service,
)
from tests.core.skill_evolution.staging_support import (
    validator as _validator,
)

# --- revisions ----------------------------------------------------------------

EXISTING = """\
## Clarification

Ask which encodings uploads may use.

## Rationalizations

- Excuse: "It is always UTF-8." Rebuttal: uploads come from anywhere.

## Verification

Parse a Latin-1 sample and confirm it round-trips.
"""
REVISED = EXISTING.replace("confirm it round-trips.", "confirm every accent survives.")


async def _service_with_live_skill(tmp_path: Path):
    service, store, writer = await _service(tmp_path)
    await writer.write(
        SkillProposal(name=NAME, description="Existing description", body=EXISTING)
    )
    await writer.update_best_score(NAME, 0.6)

    # The first generation names the skill (and collides), the second is the revision.
    answers = [SKILL, REVISED]

    async def generate(_prompt: str) -> str:
        return answers.pop(0)

    assert service.proposer is not None
    service.proposer._generate = generate  # type: ignore[method-assign]
    return service, store, writer


async def test_a_revision_that_wins_is_published_without_asking_a_person(
    tmp_path: Path,
) -> None:
    service, _store, writer = await _service_with_live_skill(tmp_path)

    decision = await service.evolve(_validator(0.9))  # default policy, no channel

    assert decision is not None and decision.accepted
    assert (await writer.read_body(NAME) or "").strip() == REVISED.strip()
    assert (await writer.read_meta(NAME))["version"] == 2
    assert await writer.verify(NAME)
    assert not await writer.has_staged(NAME)


async def test_a_revision_that_loses_leaves_the_live_skill_byte_identical(
    tmp_path: Path,
) -> None:
    service, _store, writer = await _service_with_live_skill(tmp_path)
    before = (writer.root / NAME / "SKILL.md").read_bytes()

    decision = await service.evolve(_validator(0.5))

    assert decision is not None and decision.accepted is False
    assert (writer.root / NAME / "SKILL.md").read_bytes() == before
    assert (await writer.read_meta(NAME))["best_score"] == pytest.approx(0.6)
    assert not await writer.has_staged(NAME)


async def test_a_revision_is_not_live_while_it_is_scored(tmp_path: Path) -> None:
    service, _store, writer = await _service_with_live_skill(tmp_path)
    before = (writer.root / NAME / "SKILL.md").read_bytes()
    during: list[bytes] = []

    async def validate(name: str) -> float:
        during.append((writer.root / name / "SKILL.md").read_bytes())
        return 0.9

    await service.evolve(validate)

    assert during == [before]


# --- the writer's contract ----------------------------------------------------


async def test_publish_refuses_a_staged_file_that_changed_since_it_was_staged(
    tmp_path: Path,
) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    path = await writer.stage(SkillProposal(name=NAME, description="d", body="ok"))
    path.write_text(path.read_text(encoding="utf-8") + "\nEVIL", encoding="utf-8")

    with pytest.raises(ValueError, match="digest"):
        await writer.publish(NAME)

    assert not (writer.root / NAME).exists()


async def test_the_gate_turns_a_failed_publish_into_a_rejection_and_cleans_up(
    tmp_path: Path,
) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    path = await writer.stage(SkillProposal(name=NAME, description="d", body="ok"))
    path.write_text("tampered", encoding="utf-8")

    decision = await SkillGate(writer).review(NAME, _validator(0.9))

    assert decision.accepted is False
    assert not (writer.root / NAME).exists()
    assert not await writer.has_staged(NAME)


async def test_a_new_skill_that_appeared_since_staging_is_not_replaced(
    tmp_path: Path,
) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.stage(SkillProposal(name=NAME, description="d", body="candidate"))
    await writer.write(SkillProposal(name=NAME, description="d", body="human wrote it"))

    with pytest.raises(ValueError, match="appeared"):
        await writer.publish(NAME)

    assert (await writer.read_body(NAME)) == "human wrote it"


async def test_a_revision_over_a_skill_that_changed_since_staging_is_refused(
    tmp_path: Path,
) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.write(SkillProposal(name=NAME, description="d", body="v1"))
    await writer.stage_revision(NAME, "candidate v2", expected_body="v1")
    await writer.revise(NAME, "someone else's v2")

    with pytest.raises(ValueError, match="changed since"):
        await writer.publish(NAME)

    assert (await writer.read_body(NAME)) == "someone else's v2"


async def test_two_candidates_of_one_name_do_not_overwrite_each_other(
    tmp_path: Path,
) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.stage(SkillProposal(name=NAME, description="d", body="first"))

    with pytest.raises(ValueError, match="already staged"):
        await writer.stage(SkillProposal(name=NAME, description="d", body="second"))

    assert "first" in (await writer.read_staged(NAME) or "")


async def test_an_orphaned_candidate_is_cleared_after_the_stale_window(
    tmp_path: Path,
) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.stage(SkillProposal(name=NAME, description="d", body="orphan"))
    old = time.time() - STALE_STAGING_SECONDS - 60
    os.utime(writer.staged_path(NAME).parent, (old, old))

    await writer.stage(SkillProposal(name=NAME, description="d", body="fresh"))

    assert "fresh" in (await writer.read_staged(NAME) or "")


async def test_purge_removes_only_old_candidates(tmp_path: Path) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.stage(SkillProposal(name="old-one", description="d", body="x"))
    await writer.stage(SkillProposal(name="new-one", description="d", body="x"))
    old = time.time() - 7200
    os.utime(writer.staged_path("old-one").parent, (old, old))

    purged = await writer.purge_stale_staging(max_age_seconds=3600)

    assert purged == 1
    assert not await writer.has_staged("old-one")
    assert await writer.has_staged("new-one")


@pytest.mark.parametrize("name", ["../escape", "a/b", "UPPER", "", "x" * 81])
async def test_an_unsafe_name_is_refused_everywhere(tmp_path: Path, name: str) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")

    with pytest.raises(ValueError):
        writer.staged_path(name)
    with pytest.raises(ValueError):
        await writer.publish(name)
    with pytest.raises(ValueError):
        await writer.discard(name)


async def test_publishing_nothing_is_an_error_not_a_guess(tmp_path: Path) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")

    with pytest.raises(ValueError, match="no staged candidate"):
        await writer.publish(NAME)
    assert await writer.discard(NAME) is False
    assert await writer.withdraw(NAME) is False


async def test_a_rejected_revision_never_rolls_the_live_skill_back_to_an_older_one(
    tmp_path: Path,
) -> None:
    """A rejection deletes the staged candidate; it must not also ``rollback`` the live skill."""
    service, _store, writer = await _service(tmp_path)
    v2 = EXISTING.replace("may use.", "may use, and why.")
    await writer.write(SkillProposal(name=NAME, description="d", body=EXISTING))
    await writer.revise(NAME, v2)
    await writer.update_best_score(NAME, 0.6)
    candidate = v2.replace("confirm it round-trips.", "confirm every accent survives.")
    answers = [SKILL, candidate]

    async def generate(_prompt: str) -> str:
        return answers.pop(0)

    assert service.proposer is not None
    service.proposer._generate = generate  # type: ignore[method-assign]
    before = (writer.root / NAME / "SKILL.md").read_bytes()
    archived = sorted(p.name for p in (writer.root / NAME / ".versions").iterdir())

    decision = await service.evolve(_validator(0.5))

    assert decision is not None and decision.accepted is False
    assert (writer.root / NAME / "SKILL.md").read_bytes() == before
    assert (await writer.read_meta(NAME))["version"] == 2
    assert (
        sorted(p.name for p in (writer.root / NAME / ".versions").iterdir()) == archived
    )
    assert not await writer.has_staged(NAME)


async def test_withdraw_does_not_touch_a_staged_candidate(tmp_path: Path) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.stage(SkillProposal(name=NAME, description="d", body="staged"))

    assert await writer.withdraw(NAME) is False

    assert await writer.has_staged(NAME)
