"""Revising an existing managed skill keeps its identity, history and hash chain."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from baselith.core.skill_evolution.types import SkillProposal
from baselith.core.skill_evolution.writer import ManagedSkillWriter

BODY_ONE = "## Clarification\n\nAsk.\n\n## Verification\n\nCheck one.\n"
BODY_TWO = "## Clarification\n\nAsk.\n\n## Verification\n\nCheck two.\n"
BODY_THREE = "## Clarification\n\nAsk.\n\n## Verification\n\nCheck three.\n"


def _proposal(body: str, *, description: str = "A managed skill") -> SkillProposal:
    return SkillProposal(name="managed", description=description, body=body)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _meta(root: Path) -> dict:
    return json.loads((root / "managed" / "meta.json").read_text(encoding="utf-8"))


class TestHistoryIsPinned:
    """Characterization: the version history a second write builds today."""

    async def test_a_second_write_archives_the_first_and_rollback_restores_it(
        self, tmp_path: Path
    ):
        writer = ManagedSkillWriter(tmp_path)
        first = await writer.write(_proposal(BODY_ONE))
        first_text = first.read_text(encoding="utf-8")
        first_hash = _meta(tmp_path)["content_sha256"]

        await writer.write(_proposal(BODY_TWO))

        skill = tmp_path / "managed"
        assert (skill / ".versions" / "1.md").read_text(encoding="utf-8") == first_text
        assert (await writer.read_meta("managed"))["version"] == 2
        assert await writer.verify("managed")

        assert await writer.rollback("managed") is True

        assert (skill / "SKILL.md").read_text(encoding="utf-8") == first_text
        assert _meta(tmp_path)["content_sha256"] == first_hash
        assert (await writer.read_meta("managed"))["version"] == 1
        assert not (skill / ".versions" / "1.md").exists()

    async def test_the_archive_numbering_is_stable_across_three_writes(
        self, tmp_path: Path
    ):
        writer = ManagedSkillWriter(tmp_path)
        for body in (BODY_ONE, BODY_TWO, BODY_THREE):
            await writer.write(_proposal(body))

        versions = sorted(
            p.name for p in (tmp_path / "managed" / ".versions").iterdir()
        )
        assert versions == ["1.md", "2.md"]
        assert (await writer.read_meta("managed"))["version"] == 3


class TestCreateOnlyMode:
    async def test_replace_false_refuses_an_existing_skill_and_writes_nothing(
        self, tmp_path: Path
    ):
        writer = ManagedSkillWriter(tmp_path)
        path = await writer.write(_proposal(BODY_ONE))
        before = path.read_bytes()

        with pytest.raises(ValueError, match="already exists"):
            await writer.write(_proposal(BODY_TWO), replace=False)

        assert path.read_bytes() == before
        assert not (tmp_path / "managed" / ".versions").exists()

    async def test_replace_false_creates_a_new_skill(self, tmp_path: Path):
        path = await ManagedSkillWriter(tmp_path).write(
            _proposal(BODY_ONE), replace=False
        )

        assert path.exists()

    async def test_the_default_still_archives_and_replaces(self, tmp_path: Path):
        writer = ManagedSkillWriter(tmp_path)
        await writer.write(_proposal(BODY_ONE))

        await writer.write(_proposal(BODY_TWO))

        assert "Check two" in (tmp_path / "managed" / "SKILL.md").read_text("utf-8")


class TestRevise:
    async def test_revise_refuses_a_missing_skill(self, tmp_path: Path):
        with pytest.raises(ValueError, match="does not exist"):
            await ManagedSkillWriter(tmp_path).revise("managed", BODY_TWO)

    async def test_revise_archives_the_previous_version_and_keeps_name_and_description(
        self, tmp_path: Path
    ):
        writer = ManagedSkillWriter(tmp_path)
        first = await writer.write(_proposal(BODY_ONE, description="Original words"))
        first_text = first.read_text(encoding="utf-8")

        path = await writer.revise("managed", BODY_TWO)

        text = path.read_text(encoding="utf-8")
        assert "name: managed" in text and "description: Original words" in text
        assert "Check two" in text and "Check one" not in text
        assert "version: '2'" in text
        assert (tmp_path / "managed" / ".versions" / "1.md").read_text(
            encoding="utf-8"
        ) == first_text
        assert await writer.verify("managed")

    async def test_rollback_after_a_revision_restores_the_previous_body_and_hash(
        self, tmp_path: Path
    ):
        writer = ManagedSkillWriter(tmp_path)
        first = await writer.write(_proposal(BODY_ONE))
        first_bytes, first_hash = first.read_bytes(), _meta(tmp_path)["content_sha256"]
        await writer.revise("managed", BODY_TWO)

        assert await writer.rollback("managed") is True

        assert first.read_bytes() == first_bytes
        assert _meta(tmp_path)["content_sha256"] == first_hash
        assert await writer.verify("managed")

    async def test_revise_rejects_a_body_that_breaks_the_frontmatter_round_trip(
        self, tmp_path: Path
    ):
        writer = ManagedSkillWriter(tmp_path)
        path = await writer.write(_proposal(BODY_ONE))
        before = path.read_bytes()

        with pytest.raises(ValueError):
            await writer.revise("managed", "---\nname: evil\n---\nx")

        assert path.read_bytes() == before

    async def test_revise_rejects_an_unsafe_name(self, tmp_path: Path):
        with pytest.raises(ValueError, match="unsafe"):
            await ManagedSkillWriter(tmp_path).revise("../escape", BODY_TWO)


class TestReadBody:
    async def test_it_returns_the_body_of_an_existing_skill(self, tmp_path: Path):
        writer = ManagedSkillWriter(tmp_path)
        await writer.write(_proposal(BODY_ONE))

        assert await writer.read_body("managed") == BODY_ONE.rstrip("\n")

    async def test_it_returns_none_for_a_missing_skill(self, tmp_path: Path):
        assert await ManagedSkillWriter(tmp_path).read_body("managed") is None

    async def test_it_rejects_an_unsafe_name(self, tmp_path: Path):
        with pytest.raises(ValueError, match="unsafe"):
            await ManagedSkillWriter(tmp_path).read_body("../escape")


class TestConditionalRevise:
    async def test_a_skill_that_changed_since_it_was_read_is_not_overwritten(
        self, tmp_path: Path
    ):
        writer = ManagedSkillWriter(tmp_path)
        await writer.write(_proposal(BODY_ONE))
        read_by_the_first_reviser = await writer.read_body("managed")
        # A second revision lands while the first is still being generated.
        await writer.revise("managed", BODY_TWO)
        path = tmp_path / "managed" / "SKILL.md"
        before = path.read_bytes()

        with pytest.raises(ValueError, match="changed since"):
            await writer.revise(
                "managed", BODY_THREE, expected_body=read_by_the_first_reviser
            )

        assert path.read_bytes() == before

    async def test_a_matching_expected_body_writes(self, tmp_path: Path):
        writer = ManagedSkillWriter(tmp_path)
        await writer.write(_proposal(BODY_ONE))

        await writer.revise(
            "managed", BODY_TWO, expected_body=await writer.read_body("managed")
        )

        assert "Check two" in (tmp_path / "managed" / "SKILL.md").read_text("utf-8")


class TestCreateIsExclusive:
    async def test_two_creators_racing_cannot_both_succeed(self, tmp_path: Path):
        import asyncio

        writer = ManagedSkillWriter(tmp_path)

        results = await asyncio.gather(
            *[
                writer.write(
                    _proposal(f"## Verification\n\nWriter {i}\n"), replace=False
                )
                for i in range(8)
            ],
            return_exceptions=True,
        )

        wins = [r for r in results if isinstance(r, Path)]
        losses = [r for r in results if isinstance(r, ValueError)]
        assert len(wins) == 1 and len(losses) == 7
        # No temp file is left behind and no archive was invented.
        leftovers = [p.name for p in (tmp_path / "managed").iterdir()]
        assert sorted(leftovers) == ["SKILL.md", "meta.json"]
