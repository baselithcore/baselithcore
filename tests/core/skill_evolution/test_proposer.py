"""Unit tests for SkillProposer (LLM mocked as async callables)."""

from __future__ import annotations

from pathlib import Path

from baselith.core.skill_evolution.proposer import SkillProposer
from baselith.core.skill_evolution.store import InMemoryPatternStore
from baselith.core.skill_evolution.types import Pattern, PatternKind, PatternStatus
from baselith.core.skill_evolution.writer import ManagedSkillWriter

VALID_SKILL = """---
name: avoid-utf8-assumption
description: Never assume UTF-8 when parsing uploads
---

Check encoding before parsing.

## Clarification

Ask which encodings uploads may use.

## Rationalizations

- Excuse: "It is always UTF-8." Rebuttal: uploads come from anywhere.

## Verification

Parse a Latin-1 sample and confirm it round-trips.
"""


def _pattern(fingerprint: str) -> Pattern:
    return Pattern(
        fingerprint=fingerprint,
        kind=PatternKind.FAILURE_MODE,
        title=f"Failure {fingerprint}",
        summary="parser assumed UTF-8",
    )


async def _seed(store: InMemoryPatternStore, times: int, fingerprint: str) -> Pattern:
    last = await store.upsert(_pattern(fingerprint))
    for _ in range(times - 1):
        last = await store.upsert(_pattern(fingerprint))
    return last


async def test_no_proposal_below_occurrence_threshold(tmp_path: Path) -> None:
    calls: list[str] = []

    async def generate(prompt: str) -> str:
        calls.append(prompt)
        return VALID_SKILL

    store = InMemoryPatternStore()
    await _seed(store, times=1, fingerprint="fp1")
    proposer = SkillProposer(
        store, ManagedSkillWriter(tmp_path), generate=generate, min_occurrences=2
    )
    assert await proposer.propose() is None
    assert calls == []


async def test_valid_generation_stages_skill_without_promoting(tmp_path: Path) -> None:
    async def generate(prompt: str) -> str:
        assert "parser assumed UTF-8" in prompt
        return VALID_SKILL

    store = InMemoryPatternStore()
    seeded = await _seed(store, times=2, fingerprint="fp1")
    writer = ManagedSkillWriter(tmp_path)
    proposer = SkillProposer(store, writer, generate=generate, min_occurrences=2)

    proposal = await proposer.propose()
    assert proposal is not None
    assert proposal.name == "avoid-utf8-assumption"
    assert proposal.source_pattern_ids == [seeded.id]
    # Staged outside the catalog: nothing a tenant reads exists yet.
    assert not (tmp_path / "avoid-utf8-assumption").exists()
    assert await writer.has_staged("avoid-utf8-assumption")
    # Promotion is the gate's job (after acceptance), never the proposer's.
    stored = await store.get(seeded.id)
    assert stored is not None and stored.status is PatternStatus.CANDIDATE


async def test_garbage_generation_writes_nothing(tmp_path: Path) -> None:
    async def generate(_prompt: str) -> str:
        return "no frontmatter here"

    store = InMemoryPatternStore()
    seeded = await _seed(store, times=2, fingerprint="fp1")
    proposer = SkillProposer(
        store, ManagedSkillWriter(tmp_path), generate=generate, min_occurrences=2
    )
    assert await proposer.propose() is None
    assert list(tmp_path.iterdir()) == []
    stored = await store.get(seeded.id)
    assert stored is not None and stored.status is PatternStatus.CANDIDATE


async def test_invalid_generated_name_rejected(tmp_path: Path) -> None:
    async def generate(_prompt: str) -> str:
        return '---\nname: "Invalid Name"\ndescription: d\n---\n\nbody\n'

    store = InMemoryPatternStore()
    await _seed(store, times=2, fingerprint="fp1")
    proposer = SkillProposer(
        store, ManagedSkillWriter(tmp_path), generate=generate, min_occurrences=2
    )
    assert await proposer.propose() is None
    assert list(tmp_path.iterdir()) == []


async def test_generate_exception_is_fail_soft(tmp_path: Path) -> None:
    async def generate(_prompt: str) -> str:
        raise RuntimeError("llm down")

    store = InMemoryPatternStore()
    await _seed(store, times=2, fingerprint="fp1")
    proposer = SkillProposer(
        store, ManagedSkillWriter(tmp_path), generate=generate, min_occurrences=2
    )
    assert await proposer.propose() is None


async def _refinement_lesson(store: InMemoryPatternStore, fingerprint: str) -> None:
    for _ in range(5):
        await store.upsert(
            Pattern(
                fingerprint=fingerprint,
                kind=PatternKind.REFINEMENT,
                title="a deliverable carries a total",
                summary="require the total to be recomputed before delivery",
            )
        )


async def test_a_refinement_lesson_is_never_proposed_as_a_skill(tmp_path: Path) -> None:
    calls: list[str] = []

    async def generate(prompt: str) -> str:
        calls.append(prompt)
        return VALID_SKILL

    store = InMemoryPatternStore()
    await _refinement_lesson(store, "refine-1")
    proposer = SkillProposer(
        store, ManagedSkillWriter(tmp_path), generate=generate, min_occurrences=2
    )

    assert await proposer.propose() is None
    assert calls == []


async def test_refinement_lessons_do_not_crowd_out_a_recurring_failure(
    tmp_path: Path,
) -> None:
    prompts: list[str] = []

    async def generate(prompt: str) -> str:
        prompts.append(prompt)
        return VALID_SKILL

    store = InMemoryPatternStore()
    seeded = await _seed(store, times=2, fingerprint="fp1")
    for index in range(3):
        await _refinement_lesson(store, f"refine-{index}")
    proposer = SkillProposer(
        store,
        ManagedSkillWriter(tmp_path),
        generate=generate,
        min_occurrences=2,
        max_patterns=2,
    )

    proposal = await proposer.propose()

    assert proposal is not None
    assert proposal.source_pattern_ids == [seeded.id]
    assert "recomputed before delivery" not in prompts[0]
