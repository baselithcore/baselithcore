"""The skill the docs point to as the reference carries what the docs ask of a skill.

``skills.md`` sends authors to the example plugin's ``structured-summary`` for a
reference skill and asks every production skill for a clarification, a list of
rationalizations and a verification. A reference that lacks them teaches the
opposite, and logs the loader's warning the first time the example plugin is
enabled.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from baselith.core.plugins import declarative
from baselith.core.plugins.declarative import DeclarativeSkillLoader
from baselith.core.plugins.skill_lint import missing_sections

pytestmark = [pytest.mark.unit]

SKILLS_ROOT = (
    Path(__file__).resolve().parents[4] / "baselith/plugins/example-plugin/skills"
)
SKILL = SKILLS_ROOT / "structured-summary" / "SKILL.md"


@pytest.fixture(autouse=True)
def _fresh_dedupe(monkeypatch):
    monkeypatch.setattr(declarative, "_WARNED_SKILLS", set())


def _body() -> str:
    loader = DeclarativeSkillLoader([SKILLS_ROOT], lint_sections=False)
    return loader.activate(SKILL).body


class TestTheReferenceSkillIsComplete:
    def test_it_carries_the_three_sections(self):
        assert missing_sections(_body()) == ()

    def test_the_loader_has_nothing_to_warn_about(self, caplog):
        with caplog.at_level(logging.WARNING):
            cards = DeclarativeSkillLoader([SKILLS_ROOT]).discover()

        assert [c.name for c in cards] == ["structured-summary"]
        assert not [r for r in caplog.records if "section" in r.getMessage()]

    def test_the_skill_stays_a_valid_card(self):
        card = DeclarativeSkillLoader([SKILLS_ROOT]).discover()[0]

        assert 0 < len(card.description) <= 200
        assert card.requires_approval is False and card.tools == ()


class TestTheSummaryContractIsUnchanged:
    """The sections wrap the procedure; they do not rewrite what the skill asks for."""

    @pytest.mark.parametrize(
        "needle",
        [
            "Read the CONTEXT section only",
            "**Context**",
            "**Key points**",
            "**Risks / open questions**",
            "**Next steps**",
            "under 250 words",
            "Answer in the user's language",
            "No sources, file names, or URLs",
            "If the CONTEXT is empty",
        ],
    )
    def test_the_original_instruction_is_still_there(self, needle):
        assert needle in _body()
