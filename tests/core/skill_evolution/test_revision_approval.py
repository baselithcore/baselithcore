"""A revision of a live skill is published when a person approves it, not before.

Before: only a new skill was held for a person. A revision, which every tenant
was already reading the previous version of, went live on its score alone.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any

import pytest

from baselith.core.skill_evolution.pending import APPROVAL_MARKER
from baselith.core.skill_evolution.staging import (
    PENDING_APPROVAL_SECONDS,
    STALE_STAGING_SECONDS,
)
from baselith.core.skill_evolution.types import PatternStatus
from tests.core.skill_evolution.staging_support import (
    EXISTING,
    NAME,
    OPT_OUT,
    REVISED,
    Human,
    service_with_live_skill,
    validator,
)


def _live(writer: Any) -> bytes:
    return bytes((writer.root / NAME / "SKILL.md").read_bytes())


async def _pending(tmp_path: Path) -> tuple[Any, Any, Any, dict[str, Any]]:
    """A service holding one revision that passed the gate and was not decided."""
    service, store, writer = await service_with_live_skill(tmp_path)
    decision = await service.evolve(validator(0.9))
    assert decision is not None and decision.pending and not decision.accepted
    (request,) = await writer.list_pending_approvals()
    return service, store, writer, request


async def test_an_unapproved_revision_stays_pending_and_the_live_skill_stands(
    tmp_path: Path,
) -> None:
    service, store, writer = await service_with_live_skill(tmp_path)
    before = _live(writer)

    decision = await service.evolve(validator(0.9))  # default policy, no channel

    assert decision is not None
    assert (decision.accepted, decision.pending) == (False, True)
    assert _live(writer) == before
    assert (await writer.read_meta(NAME))["best_score"] == pytest.approx(0.6)
    assert REVISED.strip() in (await writer.read_staged(NAME) or "")
    assert (await store.list_patterns())[0].status is PatternStatus.CANDIDATE


async def test_what_is_pending_can_be_listed_with_what_a_decision_needs(
    tmp_path: Path,
) -> None:
    _service, store, writer, request = await _pending(tmp_path)

    assert request["name"] == NAME and request["mode"] == "revise"
    assert request["sha256"] == await writer.staged_digest(NAME)
    assert request["score"] == pytest.approx(0.9)
    assert request["source_pattern_ids"] == [(await store.list_patterns())[0].id]


async def test_an_approved_revision_is_published_and_rollback_restores_the_previous(
    tmp_path: Path,
) -> None:
    service, store, writer, request = await _pending(tmp_path)
    before = _live(writer)

    decision = await service.decide_pending(
        NAME, approved=True, digest=request["sha256"]
    )

    assert decision.accepted and not decision.pending
    assert (await writer.read_body(NAME) or "").strip() == REVISED.strip()
    meta = await writer.read_meta(NAME)
    assert meta["version"] == 2 and meta["best_score"] == pytest.approx(0.9)
    assert await writer.verify(NAME)
    assert await writer.list_pending_approvals() == []
    assert (await store.list_patterns())[0].status is PatternStatus.PROMOTED

    assert await writer.rollback(NAME) is True

    assert _live(writer) == before
    assert (await writer.read_body(NAME) or "").strip() == EXISTING.strip()
    assert (await writer.read_meta(NAME))["version"] == 1
    assert await writer.verify(NAME), "the restored version must pass integrity"


async def test_a_denied_revision_is_deleted_and_the_live_skill_stands(
    tmp_path: Path,
) -> None:
    service, store, writer, request = await _pending(tmp_path)
    before = _live(writer)

    decision = await service.decide_pending(
        NAME, approved=False, digest=request["sha256"]
    )

    assert decision.accepted is False and decision.rolled_back
    assert _live(writer) == before
    assert not await writer.has_staged(NAME)
    assert (await store.list_patterns())[0].status is PatternStatus.CANDIDATE


async def test_an_approval_covers_only_the_text_that_was_reviewed(
    tmp_path: Path,
) -> None:
    service, _store, writer, _request = await _pending(tmp_path)
    before = _live(writer)

    with pytest.raises(ValueError, match="not the text"):
        await service.decide_pending(NAME, approved=True, digest="0" * 64)

    assert _live(writer) == before
    assert len(await writer.list_pending_approvals()) == 1


async def test_a_candidate_edited_while_pending_is_not_published(
    tmp_path: Path,
) -> None:
    service, _store, writer, request = await _pending(tmp_path)
    before = _live(writer)
    path = writer.staged_path(NAME)
    path.write_text(path.read_text(encoding="utf-8") + "\nEVIL", encoding="utf-8")

    decision = await service.decide_pending(
        NAME, approved=True, digest=request["sha256"]
    )

    assert decision.accepted is False
    assert _live(writer) == before


async def test_a_decision_on_nothing_is_an_error(tmp_path: Path) -> None:
    service, _store, _writer = await service_with_live_skill(tmp_path)

    with pytest.raises(ValueError, match="waiting for approval"):
        await service.decide_pending(NAME, approved=True, digest="0" * 64)


async def test_a_pending_revision_outlives_the_next_cycles_and_costs_them_no_revision(
    tmp_path: Path,
) -> None:
    service, _store, writer, request = await _pending(tmp_path)
    staged = writer.staged_path(NAME).parent
    old = time.time() - STALE_STAGING_SECONDS - 3600
    os.utime(staged / APPROVAL_MARKER, (old, old))
    os.utime(staged, (old, old))
    prompts: list[str] = []

    async def generate(prompt: str) -> str:
        prompts.append(prompt)
        from tests.core.skill_evolution.staging_support import SKILL

        return SKILL

    service.proposer._generate = generate
    service.proposer._rejected_at.clear()  # the cooldown is over

    assert await service.evolve(validator(0.95)) is None
    assert await service.evolve(validator(0.95)) is None

    assert await writer.list_pending_approvals() == [request]
    assert len(prompts) == 1, "one draft names the skill; then its patterns rest"


async def test_a_revision_nobody_decides_on_is_cleared_at_the_ceiling(
    tmp_path: Path,
) -> None:
    _service, _store, writer, _request = await _pending(tmp_path)
    staged = writer.staged_path(NAME).parent
    old = time.time() - PENDING_APPROVAL_SECONDS - 60
    os.utime(staged / APPROVAL_MARKER, (old, old))
    os.utime(staged, (old, old))

    assert await writer.purge_stale_staging() == 1


async def test_a_person_on_the_channel_decides_at_once(tmp_path: Path) -> None:
    service, _store, writer = await service_with_live_skill(tmp_path)
    human = Human(writer.root, answer=True)

    decision = await service.evolve(validator(0.9), human_intervention=human)

    assert decision is not None and decision.accepted and not decision.pending
    assert len(human.asked) == 1
    assert (await writer.read_meta(NAME))["version"] == 2


async def test_a_no_on_the_channel_deletes_the_revision(tmp_path: Path) -> None:
    service, _store, writer = await service_with_live_skill(tmp_path)
    before = _live(writer)

    decision = await service.evolve(
        validator(0.9), human_intervention=Human(writer.root, answer=False)
    )

    assert decision is not None
    assert (decision.accepted, decision.pending) == (False, False)
    assert _live(writer) == before
    assert not await writer.has_staged(NAME)


async def test_a_channel_that_breaks_leaves_the_revision_pending(
    tmp_path: Path,
) -> None:
    class _Broken:
        async def request_approval(self, *_: Any, **__: Any) -> bool:
            raise ConnectionError("chat is down")

    service, _store, writer = await service_with_live_skill(tmp_path)

    decision = await service.evolve(validator(0.9), human_intervention=_Broken())

    assert decision is not None and decision.pending
    assert len(await writer.list_pending_approvals()) == 1


async def test_a_shutdown_while_the_person_decides_leaves_the_revision_pending(
    tmp_path: Path,
) -> None:
    asked = asyncio.Event()

    class _Slow:
        async def request_approval(self, *_: Any, **__: Any) -> bool:
            asked.set()
            await asyncio.sleep(60)
            return True

    service, _store, writer = await service_with_live_skill(tmp_path)
    before = _live(writer)
    task = asyncio.create_task(
        service.evolve(validator(0.9), human_intervention=_Slow())
    )
    await asyncio.wait_for(asked.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _live(writer) == before
    assert len(await writer.list_pending_approvals()) == 1


async def test_the_opt_out_still_publishes_a_winning_revision(tmp_path: Path) -> None:
    service, _store, writer = await service_with_live_skill(tmp_path)

    decision = await service.evolve(validator(0.9), autonomy_policy=OPT_OUT)

    assert decision is not None and decision.accepted
    assert (await writer.read_body(NAME) or "").strip() == REVISED.strip()
    assert not await writer.has_staged(NAME)
