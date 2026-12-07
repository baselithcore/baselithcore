"""The loader warns about a hand-written skill that lacks the three sections."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from baselith.core.plugins import declarative
from baselith.core.plugins.declarative import DeclarativeSkillLoader, SkillCard

pytestmark = [pytest.mark.unit]

COMPLETE_BODY = (
    "Intro.\n\n## Clarification\n\nAsk which environment.\n\n"
    "## Rationalizations\n\n- Excuse: small change. Rebuttal: still verify.\n\n"
    "## Verification\n\nCheck the output.\n"
)
PLAIN_BODY = "# heading\n\nbody text\n"


def _skill(root: Path, subdir: str, body: str, name: str = "Sample") -> Path:
    directory = root / subdir
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "SKILL.md"
    path.write_text(
        f"---\nname: {name}\ndescription: A sample skill.\n---\n{body}",
        encoding="utf-8",
    )
    return path


@pytest.fixture(autouse=True)
def _fresh_dedupe(monkeypatch):
    monkeypatch.setattr(declarative, "_WARNED_SKILLS", set())


def _warnings(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "section" in r.getMessage()
    ]


class TestResultsArePinned:
    """Characterization: the lint changes what is logged, never what is returned."""

    def test_discover_and_activate_results_are_pinned(self, tmp_path: Path):
        path = _skill(tmp_path, "alpha", PLAIN_BODY)

        loader = DeclarativeSkillLoader([tmp_path])
        cards = loader.discover()
        loaded = loader.activate(path)

        assert cards == [
            SkillCard(
                name="Sample",
                description="A sample skill.",
                path=path.resolve() if cards[0].path.is_absolute() else path,
                version=None,
                requires_approval=False,
                tools=(),
                plugin=None,
            )
        ]
        assert loaded.body == PLAIN_BODY.rstrip("\n")
        assert loaded.card.name == "Sample"
        assert (loaded.scripts, loaded.references, loaded.assets) == ([], [], [])


class TestWarning:
    def test_discover_warns_once_per_skill_naming_the_missing_sections(
        self, tmp_path: Path, caplog
    ):
        _skill(tmp_path, "alpha", PLAIN_BODY)
        loader = DeclarativeSkillLoader([tmp_path])

        with caplog.at_level(logging.WARNING):
            loader.discover()
            loader.discover()

        (message,) = _warnings(caplog)
        assert "clarification" in message
        assert "rationalizations" in message
        assert "verification" in message
        assert "SKILL.md" in message

    def test_a_new_loader_over_the_same_skill_does_not_repeat_it(
        self, tmp_path: Path, caplog
    ):
        # The skills service builds a fresh loader on every catalog refresh.
        _skill(tmp_path, "alpha", PLAIN_BODY)

        with caplog.at_level(logging.WARNING):
            DeclarativeSkillLoader([tmp_path]).discover()
            DeclarativeSkillLoader([tmp_path]).discover()

        assert len(_warnings(caplog)) == 1

    def test_a_skill_that_changes_which_sections_it_lacks_warns_again(
        self, tmp_path: Path, caplog
    ):
        path = _skill(tmp_path, "alpha", PLAIN_BODY)

        with caplog.at_level(logging.WARNING):
            DeclarativeSkillLoader([tmp_path]).discover()
            _skill(
                tmp_path,
                "alpha",
                "## Clarification\n\nAsk.\n\n## Rationalizations\n\nNo.\n",
            )
            DeclarativeSkillLoader([tmp_path]).discover()

        messages = _warnings(caplog)
        assert len(messages) == 2
        # The first sentence names the gap; the rest is the explanation.
        gap = messages[1].split(". ")[0]
        assert "verification" in gap and "clarification" not in gap
        assert path.exists()

    def test_a_complete_skill_is_silent(self, tmp_path: Path, caplog):
        _skill(tmp_path, "alpha", COMPLETE_BODY)

        with caplog.at_level(logging.WARNING):
            DeclarativeSkillLoader([tmp_path]).discover()

        assert _warnings(caplog) == []

    def test_the_card_is_still_returned(self, tmp_path: Path):
        _skill(tmp_path, "alpha", PLAIN_BODY)

        assert [c.name for c in DeclarativeSkillLoader([tmp_path]).discover()] == [
            "Sample"
        ]

    def test_lint_sections_false_is_silent(self, tmp_path: Path, caplog):
        _skill(tmp_path, "alpha", PLAIN_BODY)

        with caplog.at_level(logging.WARNING):
            DeclarativeSkillLoader([tmp_path], lint_sections=False).discover()

        assert _warnings(caplog) == []

    def test_activate_does_not_lint(self, tmp_path: Path, caplog):
        path = _skill(tmp_path, "alpha", PLAIN_BODY)

        with caplog.at_level(logging.WARNING):
            DeclarativeSkillLoader([tmp_path]).activate(path)

        assert _warnings(caplog) == []

    def test_a_failure_in_the_lint_never_breaks_discovery(
        self, tmp_path: Path, monkeypatch
    ):
        _skill(tmp_path, "alpha", PLAIN_BODY)

        def boom(body: str):
            raise RuntimeError("lint exploded")

        monkeypatch.setattr("baselith.core.plugins.skill_lint.missing_sections", boom)

        assert len(DeclarativeSkillLoader([tmp_path]).discover()) == 1

    def test_the_dedupe_set_is_bounded(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(declarative, "_MAX_WARNED_SKILLS", 3)
        for i in range(10):
            _skill(tmp_path, f"s{i}", PLAIN_BODY, name=f"S{i}")

        DeclarativeSkillLoader([tmp_path]).discover()

        assert len(declarative._WARNED_SKILLS) <= 3
