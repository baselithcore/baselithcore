"""Shared fixtures for the staging and gate tests (not a test module)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.skill_evolution.gating import SkillGate
from baselith.core.skill_evolution.proposer import SkillProposer
from baselith.core.skill_evolution.service import SkillEvolutionService
from baselith.core.skill_evolution.store import InMemoryPatternStore
from baselith.core.skill_evolution.types import Pattern, PatternKind, SkillProposal
from baselith.core.skill_evolution.writer import ManagedSkillWriter

NAME = "avoid-utf8-assumption"
OPT_OUT = AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS)

SKILL = f"""---
name: {NAME}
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


def validator(score: float):
    async def validate(_name: str) -> float:
        return score

    return validate


class Human:
    """An approval channel that records what it was asked and what the disk held."""

    def __init__(self, root: Path, *, answer: bool) -> None:
        self._root = root
        self._answer = answer
        self.asked: list[dict[str, Any]] = []
        self.live_while_asked: list[bool] = []

    async def request_approval(self, description: str, *, timeout=None, context=None):
        self.asked.append({"description": description, **(context or {})})
        self.live_while_asked.append((self._root / NAME).exists())
        return self._answer


async def make_service(
    tmp_path: Path, *, generated: str = SKILL, **proposer_kwargs: Any
) -> tuple[SkillEvolutionService, InMemoryPatternStore, ManagedSkillWriter]:
    store = InMemoryPatternStore()
    for _ in range(2):
        await store.upsert(
            Pattern(
                fingerprint="fp",
                kind=PatternKind.FAILURE_MODE,
                title="Uploads decoded as UTF-8",
                summary="decoder assumed UTF-8 and corrupted accents",
            )
        )
    writer = ManagedSkillWriter(tmp_path / "managed")

    async def generate(_prompt: str) -> str:
        return generated

    service = SkillEvolutionService(
        store,
        writer,
        proposer=SkillProposer(
            store, writer, generate=generate, min_occurrences=2, **proposer_kwargs
        ),
        gate=SkillGate(writer),
    )
    return service, store, writer


def disk(tmp_path: Path) -> list[str]:
    """Every file the evolution left, catalog and staging alike."""
    return sorted(
        str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()
    )


EXISTING = """\
## Clarification

Ask which encodings uploads may use.

## Rationalizations

- Excuse: "It is always UTF-8." Rebuttal: uploads come from anywhere.

## Verification

Parse a Latin-1 sample and confirm it round-trips.
"""
REVISED = EXISTING.replace("confirm it round-trips.", "confirm every accent survives.")


async def service_with_live_skill(
    tmp_path: Path,
) -> tuple[SkillEvolutionService, InMemoryPatternStore, ManagedSkillWriter]:
    """A service whose next cycle revises the live skill ``NAME`` (best 0.6)."""
    service, store, writer = await make_service(tmp_path)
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
