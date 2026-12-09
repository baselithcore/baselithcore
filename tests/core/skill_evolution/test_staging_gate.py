"""A candidate skill is judged outside the catalog and published only on acceptance.

Before: the proposer wrote the generated skill straight into the managed root,
the gate scored it there and a person decided about it there. So a skill that was
then rejected or denied stayed on disk if it was a first version (no archive to
restore), hash-valid and listed to every tenant, and was live for the whole wait.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from baselith.core.plugins.skills_service import SkillService
from baselith.core.skill_evolution.gating import SkillGate
from baselith.core.skill_evolution.types import (
    GateDecision,
    PatternStatus,
    SkillProposal,
)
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

# --- staging keeps the candidate out of the catalog ---------------------------


async def test_a_staged_candidate_is_in_no_catalog(tmp_path: Path) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")

    await writer.stage(SkillProposal(name=NAME, description="d", body="body"))

    class _NoPlugins:
        def get_all_skill_roots(self) -> dict[str, Path]:
            return {}

    catalog = SkillService(
        _NoPlugins(),  # type: ignore[arg-type]
        extra_roots=[("managed", writer.root)],
    ).catalog()
    assert catalog == []
    assert not (writer.root / NAME).exists()
    assert writer.staged_path(NAME).exists()
    assert not writer.staged_path(NAME).is_relative_to(writer.root)


async def test_the_staging_root_is_outside_the_catalog_root(tmp_path: Path) -> None:
    writer = ManagedSkillWriter(tmp_path / "skills" / "managed")

    assert not writer.staging_root.is_relative_to(writer.root)
    assert not writer.root.is_relative_to(writer.staging_root)


@pytest.mark.parametrize("where", ["inside", "same", "parent"])
def test_a_staging_root_that_overlaps_the_catalog_is_refused(
    tmp_path: Path, where: str
) -> None:
    root = tmp_path / "skills" / "managed"
    staging = {
        "inside": root / "staging",
        "same": root,
        "parent": tmp_path / "skills",
    }[where]

    with pytest.raises(ValueError, match="overlap"):
        ManagedSkillWriter(root, staging_root=staging)


async def test_the_validator_can_read_the_candidate_while_it_is_staged(
    tmp_path: Path,
) -> None:
    service, _store, writer = await _service(tmp_path)
    seen: list[str] = []

    async def validate(name: str) -> float:
        seen.append(writer.staged_path(name).read_text(encoding="utf-8"))
        assert not (writer.root / name).exists()
        return 0.9

    decision = await service.evolve(validate, autonomy_policy=OPT_OUT)

    assert decision is not None and decision.accepted
    assert seen and "Check encoding before parsing." in seen[0]


# --- a rejected first version leaves nothing ----------------------------------


@pytest.mark.parametrize("score", [0.0, 0.2, 0.49])
async def test_a_first_version_below_the_minimum_is_rejected_and_leaves_nothing(
    tmp_path: Path, score: float
) -> None:
    service, store, _writer = await _service(tmp_path)

    decision = await service.evolve(_validator(score), autonomy_policy=OPT_OUT)

    assert decision is not None and decision.accepted is False
    assert decision.rolled_back is True
    assert _disk(tmp_path) == []
    pattern = (await store.list_patterns())[0]
    assert pattern.status is PatternStatus.CANDIDATE


async def test_a_live_first_version_that_scores_zero_is_rejected_and_removed(
    tmp_path: Path,
) -> None:
    """The old rule, ``best is None or score > best``, let 0.0 through, and a
    first version has no archive to roll back to."""
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.write(SkillProposal(name=NAME, description="d", body="v1"))

    decision = await SkillGate(writer).review(NAME, _validator(0.0))

    assert decision.accepted is False
    assert not (writer.root / NAME).exists()  # a first version has no archive: removed


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
async def test_a_score_that_is_not_a_finite_number_is_rejected(
    tmp_path: Path, bad: float
) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.stage(SkillProposal(name=NAME, description="d", body="body"))

    decision = await SkillGate(writer).review(NAME, _validator(bad))

    assert decision.accepted is False
    assert not await writer.has_staged(NAME)
    assert not (writer.root / NAME).exists()


async def test_a_raising_validator_deletes_the_staged_candidate(
    tmp_path: Path,
) -> None:
    service, _store, _writer = await _service(tmp_path)

    async def broken(_name: str) -> float:
        raise RuntimeError("eval infra down")

    decision = await service.evolve(broken, autonomy_policy=OPT_OUT)

    assert decision is not None and decision.accepted is False
    assert _disk(tmp_path) == []


async def test_a_rejected_live_first_version_is_removed_not_left_behind(
    tmp_path: Path,
) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.write(SkillProposal(name=NAME, description="d", body="v1"))

    decision = await SkillGate(writer).review(NAME, _validator(0.1))

    assert decision.accepted is False and decision.rolled_back is True
    assert not (writer.root / NAME).exists()


async def test_an_accepted_first_version_is_not_removed_by_a_later_lower_review(
    tmp_path: Path,
) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.write(SkillProposal(name=NAME, description="d", body="v1"))
    gate = SkillGate(writer)
    assert (await gate.review(NAME, _validator(0.8))).accepted

    decision = await gate.review(NAME, _validator(0.6))

    assert decision.accepted is False
    assert (writer.root / NAME / "SKILL.md").exists()


@pytest.mark.parametrize("bad", [0.0, -0.1, 1.5])
def test_the_first_version_minimum_must_be_a_real_score(
    tmp_path: Path, bad: float
) -> None:
    with pytest.raises(ValueError):
        SkillGate(ManagedSkillWriter(tmp_path), min_first_score=bad)


async def test_a_deployment_can_raise_the_first_version_minimum(
    tmp_path: Path,
) -> None:
    writer = ManagedSkillWriter(tmp_path / "managed")
    await writer.stage(SkillProposal(name=NAME, description="d", body="body"))

    decision = await SkillGate(writer, min_first_score=0.9).review(
        NAME, _validator(0.8)
    )

    assert decision.accepted is False


# --- a person decides while nothing is live -----------------------------------


async def test_a_new_skill_needs_a_person_by_default_and_is_denied_without_one(
    tmp_path: Path,
) -> None:
    service, store, _writer = await _service(tmp_path)

    decision = await service.evolve(_validator(0.95))  # no policy, no channel

    assert decision is not None and decision.accepted is False
    assert _disk(tmp_path) == []
    assert (await store.list_patterns())[0].status is PatternStatus.CANDIDATE


async def test_the_skill_is_not_live_while_the_person_decides_and_is_deleted_on_no(
    tmp_path: Path,
) -> None:
    service, _store, writer = await _service(tmp_path)
    human = _Human(writer.root, answer=False)

    decision = await service.evolve(_validator(0.95), human_intervention=human)

    assert decision is not None and decision.accepted is False
    assert human.live_while_asked == [False]
    assert _disk(tmp_path) == []


async def test_the_request_carries_the_digest_and_a_preview_of_what_is_approved(
    tmp_path: Path,
) -> None:
    service, _store, writer = await _service(tmp_path)
    human = _Human(writer.root, answer=True)

    decision = await service.evolve(_validator(0.95), human_intervention=human)

    assert decision is not None and decision.accepted is True
    (asked,) = human.asked
    published = (writer.root / NAME / "SKILL.md").read_bytes()
    import hashlib

    assert asked["args_digest"] == hashlib.sha256(published).hexdigest()
    assert "Check encoding before parsing." in asked["args_preview"]
    assert "shared skill catalog" in asked["description"]


async def test_an_approved_new_skill_is_published_whole_and_verified(
    tmp_path: Path,
) -> None:
    service, store, writer = await _service(tmp_path)
    human = _Human(writer.root, answer=True)

    decision = await service.evolve(_validator(0.95), human_intervention=human)

    assert decision is not None and decision.accepted and decision.staged
    assert human.live_while_asked == [False]
    assert await writer.verify(NAME)
    meta = await writer.read_meta(NAME)
    assert meta["best_score"] == pytest.approx(0.95)
    assert meta["version"] == 1
    assert not await writer.has_staged(NAME)
    assert (await store.list_patterns())[0].status is PatternStatus.PROMOTED
    assert not list(writer.root.glob("*/stage.json"))


async def test_a_deployment_opts_out_of_the_review_with_a_policy_of_its_own(
    tmp_path: Path,
) -> None:
    service, _store, writer = await _service(tmp_path)

    decision = await service.evolve(_validator(0.95), autonomy_policy=OPT_OUT)

    assert decision is not None and decision.accepted
    assert await writer.verify(NAME)


async def test_an_error_while_judging_deletes_the_candidate_and_is_raised(
    tmp_path: Path,
) -> None:
    service, _store, _writer = await _service(tmp_path)

    async def explode(*_a: Any, **_k: Any) -> GateDecision:
        raise RuntimeError("gate crashed")

    assert service.gate is not None
    service.gate.review = explode  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="gate crashed"):
        await service.evolve(_validator(0.9), autonomy_policy=OPT_OUT)

    assert _disk(tmp_path) == []


async def test_a_cancelled_run_deletes_the_candidate(tmp_path: Path) -> None:
    import asyncio

    service, _store, _writer = await _service(tmp_path)
    started = asyncio.Event()

    async def hang(_name: str) -> float:
        started.set()
        await asyncio.sleep(60)
        return 1.0

    task = asyncio.create_task(service.evolve(hang, autonomy_policy=OPT_OUT))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _disk(tmp_path) == []
