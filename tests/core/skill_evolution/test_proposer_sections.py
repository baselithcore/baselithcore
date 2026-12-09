"""A generated skill must carry the clarification, rationalizations and verification sections."""

from __future__ import annotations

import logging
from pathlib import Path

from baselith.core.skill_evolution.proposer import SkillProposer
from baselith.core.skill_evolution.store import InMemoryPatternStore
from baselith.core.skill_evolution.types import Pattern, PatternKind
from baselith.core.skill_evolution.writer import ManagedSkillWriter

COMPLETE_SKILL = """---
name: avoid-utf8-assumption
description: Never assume UTF-8 when parsing uploads
---

## Clarification

Ask which encodings uploads may use.

## Rationalizations

- Excuse: "It is always UTF-8." Rebuttal: uploads come from anywhere.

## Verification

Parse a Latin-1 sample and confirm it round-trips.
"""

BARE_SKILL = """---
name: avoid-utf8-assumption
description: Never assume UTF-8 when parsing uploads
---

Check encoding before parsing.
"""


async def _proposer(
    tmp_path: Path, generated: str, **kwargs: object
) -> tuple[SkillProposer, InMemoryPatternStore]:
    store = InMemoryPatternStore()
    for _ in range(2):
        await store.upsert(
            Pattern(
                fingerprint="fp1",
                kind=PatternKind.FAILURE_MODE,
                title="Failure fp1",
                summary="parser assumed UTF-8",
            )
        )

    async def generate(_prompt: str) -> str:
        return generated

    return (
        SkillProposer(
            store,
            ManagedSkillWriter(tmp_path),
            generate=generate,
            min_occurrences=2,
            **kwargs,  # type: ignore[arg-type]
        ),
        store,
    )


async def test_a_new_skill_is_written_byte_for_byte(tmp_path: Path) -> None:
    """Characterization: what a complete document becomes on disk."""
    proposer, _ = await _proposer(tmp_path, COMPLETE_SKILL)

    assert await proposer.propose() is not None
    # Staged, not live: the catalog sees nothing until the gate publishes.
    assert not (tmp_path / "avoid-utf8-assumption").exists()
    await ManagedSkillWriter(tmp_path).publish("avoid-utf8-assumption")

    skill = tmp_path / "avoid-utf8-assumption"
    assert (skill / "SKILL.md").read_text(encoding="utf-8") == (
        "---\nname: avoid-utf8-assumption\n"
        "description: Never assume UTF-8 when parsing uploads\n"
        "version: '1'\n---\n\n"
        "## Clarification\n\nAsk which encodings uploads may use.\n\n"
        '## Rationalizations\n\n- Excuse: "It is always UTF-8." Rebuttal: uploads '
        "come from anywhere.\n\n"
        "## Verification\n\nParse a Latin-1 sample and confirm it round-trips.\n"
    )
    assert (skill / "meta.json").read_text(encoding="utf-8") == (
        '{\n  "best_score": null,\n  "content_sha256": '
        '"978a026cd77b94036f1715fb396cc16a6e60e84a583e0cd0809c7219052361b0"\n}'
    )


async def test_a_document_missing_sections_is_dropped_and_nothing_is_written(
    tmp_path: Path,
) -> None:
    root = tmp_path / "managed"
    proposer, _ = await _proposer(root, BARE_SKILL)

    assert await proposer.propose() is None
    assert not root.exists()


async def test_the_missing_sections_are_named_in_the_log(
    tmp_path: Path, caplog
) -> None:
    proposer, _ = await _proposer(tmp_path, BARE_SKILL)

    with caplog.at_level(logging.WARNING):
        await proposer.propose()

    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "clarification" in messages and "verification" in messages


async def test_a_document_missing_only_one_section_is_still_dropped(
    tmp_path: Path,
) -> None:
    almost = COMPLETE_SKILL.replace("## Verification", "## Wrap up")
    proposer, _ = await _proposer(tmp_path / "managed", almost)

    assert await proposer.propose() is None


async def test_a_dropped_document_leaves_the_patterns_candidates(
    tmp_path: Path,
) -> None:
    proposer, store = await _proposer(tmp_path, BARE_SKILL)

    await proposer.propose()

    for pattern in await store.list_patterns(limit=10):
        assert pattern.status.value == "candidate"


async def test_require_sections_false_keeps_the_old_behaviour(
    tmp_path: Path,
) -> None:
    proposer, _ = await _proposer(tmp_path, BARE_SKILL, require_sections=False)

    proposal = await proposer.propose()

    assert proposal is not None
    assert await ManagedSkillWriter(tmp_path).has_staged("avoid-utf8-assumption")


async def test_the_writer_alone_still_accepts_any_body(tmp_path: Path) -> None:
    from baselith.core.skill_evolution.types import SkillProposal

    writer = ManagedSkillWriter(tmp_path)

    path = await writer.write(
        SkillProposal(name="plain", description="d", body="just text")
    )

    assert path.exists()


async def test_the_instructions_ask_for_the_three_sections(tmp_path: Path) -> None:
    prompts: list[str] = []
    store = InMemoryPatternStore()
    for _ in range(2):
        await store.upsert(
            Pattern(
                fingerprint="fp1",
                kind=PatternKind.FAILURE_MODE,
                title="t",
                summary="s",
            )
        )

    async def generate(prompt: str) -> str:
        prompts.append(prompt)
        return COMPLETE_SKILL

    await SkillProposer(
        store, ManagedSkillWriter(tmp_path), generate=generate, min_occurrences=2
    ).propose()

    (prompt,) = prompts
    for heading in ("Clarification", "Rationalizations", "Verification"):
        assert heading in prompt
