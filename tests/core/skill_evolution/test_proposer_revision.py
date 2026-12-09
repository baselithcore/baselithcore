"""A generated skill that collides with an existing one becomes a bounded revision."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from baselith.core.skill_evolution.proposer import SkillProposer
from baselith.core.skill_evolution.store import InMemoryPatternStore
from baselith.core.skill_evolution.types import Pattern, PatternKind, SkillProposal
from baselith.core.skill_evolution.writer import ManagedSkillWriter

NAME = "avoid-utf8-assumption"

EXISTING_BODY = """\
## Clarification

Ask which encodings uploads may use.
Ask whether a byte-order mark can appear.
Ask who produces the files.

## Process

1. Detect the encoding of the upload.
2. Decode with the detected encoding.
3. Reject what cannot be decoded.

## Rationalizations

- Excuse: "It is always UTF-8." Rebuttal: uploads come from anywhere.
- Excuse: "The library detects it." Rebuttal: detection is a guess.
- Excuse: "Latin-1 never fails." Rebuttal: it never fails and is often wrong.

## Verification

Parse a Latin-1 sample and confirm it round-trips.
Parse a UTF-16 sample with a BOM and confirm it round-trips.
Confirm a binary file is rejected, not decoded.
"""

DRAFT = f"""---
name: {NAME}
description: A brand-new draft that must never reach the disk
---

## Clarification

Draft.

## Rationalizations

Draft.

## Verification

Draft.
"""


def _lines(body: str) -> list[str]:
    return body.rstrip("\n").split("\n")


def _revised(
    *, edit: Callable[[list[str]], list[str]], existing: str = EXISTING_BODY
) -> str:
    return "\n".join(edit(_lines(existing)))


async def _setup(
    tmp_path: Path,
    responses: list[str | Exception],
    *,
    existing: str | None = EXISTING_BODY,
    **kwargs: object,
) -> tuple[SkillProposer, ManagedSkillWriter, list[str], InMemoryPatternStore]:
    writer = ManagedSkillWriter(tmp_path)
    if existing is not None:
        await writer.write(
            SkillProposal(name=NAME, description="Existing description", body=existing)
        )
    store = InMemoryPatternStore()
    for _ in range(2):
        await store.upsert(
            Pattern(
                fingerprint="fp1",
                kind=PatternKind.FAILURE_MODE,
                title="Uploads decoded as UTF-8",
                summary="decoder assumed UTF-8 and corrupted accents",
            )
        )
    prompts: list[str] = []
    queue = list(responses)

    async def generate(prompt: str) -> str:
        prompts.append(prompt)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    proposer = SkillProposer(
        store,
        writer,
        generate=generate,
        min_occurrences=2,
        **kwargs,  # type: ignore[arg-type]
    )
    return proposer, writer, prompts, store


def _skill_bytes(tmp_path: Path) -> bytes:
    return (tmp_path / NAME / "SKILL.md").read_bytes()


def _small_edit(lines: list[str]) -> list[str]:
    """Three changed lines, all inside the Verification section."""
    out = list(lines)
    out[-3] = "Parse a Latin-1 sample and confirm every accent survives."
    out[-2] = "Parse a UTF-16 sample with a BOM and confirm the BOM is dropped."
    out[-1] = "Confirm a binary file is rejected and reported, never decoded."
    return out


async def test_a_colliding_name_becomes_a_bounded_revision(tmp_path: Path) -> None:
    revised = _revised(edit=_small_edit)
    proposer, writer, prompts, _ = await _setup(tmp_path, [DRAFT, revised])

    proposal = await proposer.propose()

    assert proposal is not None and proposal.name == NAME
    assert proposal.description == "Existing description"
    # Staged: the live skill is untouched until the gate publishes it.
    assert (await writer.read_body(NAME)) == EXISTING_BODY.rstrip("\n")
    assert (await writer.read_meta(NAME))["version"] == 1
    await writer.publish(NAME)
    assert (await writer.read_body(NAME)) == revised
    assert (await writer.read_meta(NAME))["version"] == 2
    assert (tmp_path / NAME / ".versions" / "1.md").exists()
    # The second model call saw the existing body and the failure notes.
    assert len(prompts) == 2
    assert "Ask which encodings uploads may use." in prompts[1]
    assert "Uploads decoded as UTF-8" in prompts[1]


async def test_the_full_draft_is_never_written_over_an_existing_skill(
    tmp_path: Path,
) -> None:
    proposer, writer, _, _ = await _setup(tmp_path, [DRAFT, EXISTING_BODY])
    before = _skill_bytes(tmp_path)

    assert await proposer.propose() is None  # revision identical to the parent

    assert _skill_bytes(tmp_path) == before
    assert "Draft." not in (await writer.read_body(NAME) or "")


async def test_a_revision_over_the_line_bound_leaves_the_file_byte_identical(
    tmp_path: Path,
) -> None:
    def rewrite_everything(lines: list[str]) -> list[str]:
        return [f"{line} (reworded)" if line else line for line in lines]

    proposer, _, _, _ = await _setup(
        tmp_path, [DRAFT, _revised(edit=rewrite_everything)], max_changed_lines=5
    )
    before = _skill_bytes(tmp_path)

    # Sixteen lines reworded against a bound of five: the diff rejects it
    # before any section is counted.
    assert await proposer.propose() is None

    assert _skill_bytes(tmp_path) == before


async def test_a_crlf_revision_is_rejected(tmp_path: Path) -> None:
    revised = _revised(edit=_small_edit).replace("\n", "\r\n")
    proposer, _, _, _ = await _setup(tmp_path, [DRAFT, revised])
    before = _skill_bytes(tmp_path)

    assert await proposer.propose() is None

    assert _skill_bytes(tmp_path) == before


async def test_a_revision_that_only_changes_trailing_whitespace_is_not_a_revision(
    tmp_path: Path,
) -> None:
    proposer, _, _, _ = await _setup(tmp_path, [DRAFT, EXISTING_BODY + "\n\n"])
    before = _skill_bytes(tmp_path)

    assert await proposer.propose() is None

    assert _skill_bytes(tmp_path) == before


async def test_a_revision_touching_three_sections_is_rejected(tmp_path: Path) -> None:
    def touch_three(lines: list[str]) -> list[str]:
        out = list(lines)
        out[2] = "Ask which encodings uploads may legitimately use."  # Clarification
        out[8] = "2. Decode with the detected encoding, never a default."  # Process
        out[-1] = "Confirm a binary file is rejected and reported."  # Verification
        return out

    proposer, _, _, _ = await _setup(tmp_path, [DRAFT, _revised(edit=touch_three)])
    before = _skill_bytes(tmp_path)

    assert await proposer.propose() is None

    assert _skill_bytes(tmp_path) == before


async def test_two_sections_may_change_together(tmp_path: Path) -> None:
    def touch_two(lines: list[str]) -> list[str]:
        out = list(lines)
        out[2] = "Ask which encodings uploads may legitimately use."
        out[-1] = "Confirm a binary file is rejected and reported."
        return out

    proposer, writer, _, _ = await _setup(tmp_path, [DRAFT, _revised(edit=touch_two)])

    assert await proposer.propose() is not None
    await writer.publish(NAME)
    assert (await writer.read_meta(NAME))["version"] == 2


async def test_a_revision_that_drops_a_required_section_is_rejected(
    tmp_path: Path,
) -> None:
    def drop_verification(lines: list[str]) -> list[str]:
        return lines[: lines.index("## Verification")]

    proposer, _, _, _ = await _setup(
        tmp_path, [DRAFT, _revised(edit=drop_verification)], max_changed_lines=40
    )
    before = _skill_bytes(tmp_path)

    assert await proposer.propose() is None

    assert _skill_bytes(tmp_path) == before


async def test_a_parent_that_already_lacks_a_section_may_still_be_revised(
    tmp_path: Path,
) -> None:
    bare = "## Process\n\n1. Detect.\n2. Decode.\n3. Reject.\n"
    revised = (
        "## Process\n\n1. Detect.\n2. Decode with the detected encoding.\n3. Reject."
    )
    proposer, writer, _, _ = await _setup(tmp_path, [DRAFT, revised], existing=bare)

    assert await proposer.propose() is not None
    await writer.publish(NAME)
    assert "detected encoding" in (await writer.read_body(NAME) or "")


async def test_a_failing_second_call_changes_nothing(tmp_path: Path) -> None:
    proposer, _, _, _ = await _setup(tmp_path, [DRAFT, RuntimeError("llm down")])
    before = _skill_bytes(tmp_path)

    assert await proposer.propose() is None

    assert _skill_bytes(tmp_path) == before


async def test_a_new_name_still_takes_the_create_path(tmp_path: Path) -> None:
    proposer, writer, prompts, _ = await _setup(
        tmp_path,
        [DRAFT.replace(NAME, "a-different-skill")],
        existing=EXISTING_BODY,
    )

    proposal = await proposer.propose()

    assert proposal is not None and proposal.name == "a-different-skill"
    assert len(prompts) == 1
    assert (await writer.read_meta("a-different-skill"))["version"] == 0  # staged
    await writer.publish("a-different-skill")
    assert (await writer.read_meta("a-different-skill"))["version"] == 1


async def test_a_skill_that_appears_between_the_check_and_the_write_is_not_overwritten(
    tmp_path: Path, monkeypatch
) -> None:
    proposer, writer, _, _ = await _setup(tmp_path, [DRAFT])
    before = _skill_bytes(tmp_path)

    async def not_there_yet(_name: str) -> None:
        return None

    monkeypatch.setattr(writer, "read_body", not_there_yet)

    assert await proposer.propose() is None

    assert _skill_bytes(tmp_path) == before


async def test_a_bare_draft_for_a_new_name_is_still_dropped(tmp_path: Path) -> None:
    bare = "---\nname: brand-new\ndescription: d\n---\n\nJust steps.\n"
    root = tmp_path / "managed"
    proposer, _, _, _ = await _setup(root, [bare], existing=None)

    assert await proposer.propose() is None
    assert not (root / "brand-new").exists()


async def test_a_bare_draft_that_collides_is_not_judged_on_its_own_sections(
    tmp_path: Path,
) -> None:
    # The draft of a colliding name is discarded; only the revision is judged.
    bare_draft = f"---\nname: {NAME}\ndescription: d\n---\n\nJust steps.\n"
    proposer, writer, _, _ = await _setup(
        tmp_path, [bare_draft, _revised(edit=_small_edit)]
    )

    assert await proposer.propose() is not None
    await writer.publish(NAME)
    assert (await writer.read_meta(NAME))["version"] == 2


@pytest.mark.parametrize("bad", [0, -1])
async def test_a_non_positive_bound_is_rejected(tmp_path: Path, bad: int) -> None:
    store = InMemoryPatternStore()

    async def generate(_prompt: str) -> str:
        return ""

    with pytest.raises(ValueError):
        SkillProposer(
            store,
            ManagedSkillWriter(tmp_path),
            generate=generate,
            max_changed_lines=bad,
        )
    with pytest.raises(ValueError):
        SkillProposer(
            store,
            ManagedSkillWriter(tmp_path),
            generate=generate,
            max_sections_changed=bad,
        )


async def test_an_unreadable_existing_skill_is_left_alone_not_raised_on(
    tmp_path: Path,
) -> None:
    proposer, _, _, _ = await _setup(tmp_path, [DRAFT])
    skill = tmp_path / NAME / "SKILL.md"
    skill.write_text("no frontmatter at all\n", encoding="utf-8")
    before = skill.read_bytes()

    assert await proposer.propose() is None

    assert skill.read_bytes() == before


async def test_a_yaml_error_in_the_existing_skill_is_left_alone(
    tmp_path: Path,
) -> None:
    proposer, _, _, _ = await _setup(tmp_path, [DRAFT])
    skill = tmp_path / NAME / "SKILL.md"
    skill.write_text("---\nname: [unclosed\n---\nbody\n", encoding="utf-8")
    before = skill.read_bytes()

    assert await proposer.propose() is None

    assert skill.read_bytes() == before


async def test_a_skill_revised_while_this_revision_was_generated_is_not_overwritten(
    tmp_path: Path,
) -> None:
    store_writer = ManagedSkillWriter(tmp_path)
    revised = _revised(edit=_small_edit)
    newer = _revised(edit=_small_edit).replace("Parse a Latin-1", "Decode a Latin-1")

    proposer, writer, _, _ = await _setup(tmp_path, [DRAFT, revised])
    original_generate = proposer._generate

    async def generate_then_lose_the_race(prompt: str) -> str:
        answer = await original_generate(prompt)
        if "CURRENT VERSION" in prompt:  # the revision call
            await store_writer.revise(NAME, newer)
        return answer

    proposer._generate = generate_then_lose_the_race  # type: ignore[method-assign]

    assert await proposer.propose() is None

    assert (await writer.read_body(NAME)) == newer
