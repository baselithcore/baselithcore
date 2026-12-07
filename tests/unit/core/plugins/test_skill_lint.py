"""The section lint of a SKILL.md body: clarification, rationalizations, verification."""

from __future__ import annotations

from itertools import pairwise

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from baselith.core.plugins.skill_lint import (
    REQUIRED_SECTIONS,
    SkillSection,
    missing_sections,
    split_sections,
)

pytestmark = [pytest.mark.unit]

COMPLETE = """\
Intro text.

## Clarification Gates

Before starting, settle which environment this targets.

## Process

1. Do the thing.

## Rationalizations (Agent Excuses)

- **Excuse:** "It is only a small change."
  **Rebuttal:** Small changes break things too.

## Verification

Do not call it done until the output is checked.
"""


def test_the_required_sections_are_the_three_named_ones():
    assert REQUIRED_SECTIONS == ("clarification", "rationalizations", "verification")


def test_a_complete_skill_has_no_missing_sections():
    assert missing_sections(COMPLETE) == ()


def test_each_missing_section_is_named_in_a_stable_order():
    assert missing_sections("# Skill\n\nOnly a process.\n") == REQUIRED_SECTIONS
    assert missing_sections(COMPLETE.replace("## Verification", "## Wrap up")) == (
        "verification",
    )
    assert missing_sections(
        COMPLETE.replace("## Clarification Gates", "## Setup").replace(
            "## Verification", "## Wrap up"
        )
    ) == ("clarification", "verification")


def test_a_heading_inside_a_code_fence_does_not_count():
    body = "## Process\n\n```md\n## Verification\n\nproof\n```\n"
    assert "verification" in missing_sections(body)


def test_a_heading_inside_a_tilde_fence_does_not_count():
    body = "## Process\n\n~~~\n## Verification\nproof\n~~~\n"
    assert "verification" in missing_sections(body)


def test_a_longer_fence_is_not_closed_by_a_shorter_one():
    body = "## Process\n\n````\n```\n## Verification\nproof\n```\n````\n"
    assert "verification" in missing_sections(body)


@pytest.mark.parametrize(
    "heading",
    [
        "### verification:",
        "# VERIFICATION",
        "## 3. Verification",
        "## **Verification**",
        "## Verification ##",
        "## Verification (done means done)",
        "## Verify the result",
    ],
)
def test_the_heading_spellings_that_count(heading):
    body = f"{heading}\n\nCheck the result against the source.\n"
    assert "verification" not in missing_sections(body)


@pytest.mark.parametrize(
    "word", ["Rationalizations", "Rationalisations", "rationalization"]
)
def test_both_spellings_of_rationalizations_count(word):
    assert "rationalizations" not in missing_sections(f"## {word}\n\nan excuse\n")


def test_a_fourth_level_heading_does_not_open_a_section():
    assert "verification" in missing_sections("#### Verification\n\nproof\n")


def test_a_heading_without_content_does_not_count():
    body = "## Clarification\n\n## Rationalizations\n\n## Verification\n"
    assert missing_sections(body) == REQUIRED_SECTIONS


def test_a_section_whose_content_is_a_subsection_counts():
    body = "## Verification\n\n### Detail\n\nreal content\n"
    assert "verification" not in missing_sections(body)


def test_the_sections_cover_the_body_without_gaps_or_overlaps():
    lines = COMPLETE.splitlines()
    sections = split_sections(COMPLETE)

    assert sections[0].start == 0 and sections[-1].end == len(lines)
    for before, after in pairwise(sections):
        assert before.end == after.start


def test_split_sections_labels_the_required_ones():
    keyed = {s.key: s for s in split_sections(COMPLETE) if s.key}

    assert set(keyed) == set(REQUIRED_SECTIONS)
    assert isinstance(keyed["verification"], SkillSection)
    assert keyed["verification"].title == "Verification"


def test_a_body_with_no_headings_is_one_unlabelled_section():
    (only,) = split_sections("just text\nmore text\n")

    assert only.key is None and (only.start, only.end) == (0, 2)


def test_an_empty_body_has_no_sections_and_misses_all_three():
    assert split_sections("") == []
    assert missing_sections("") == REQUIRED_SECTIONS


@settings(max_examples=100, deadline=None)
@given(st.text(max_size=2000))
def test_any_text_is_handled_without_error_and_partitioned(body):
    sections = split_sections(body)
    lines = body.splitlines()

    if lines:
        assert sections[0].start == 0 and sections[-1].end == len(lines)
        for before, after in pairwise(sections):
            assert before.end == after.start
    assert set(missing_sections(body)) <= set(REQUIRED_SECTIONS)


@pytest.mark.parametrize(
    "line",
    [
        "## a" + " " * 200_000 + "b",
        "## " + "\t " * 100_000 + "x",
        "## title " + "# " * 100_000,
        "#" * 200_000,
        " " * 200_000 + "# x",
        "```" + "`" * 200_000,
        "~~~" + " " * 200_000 + "x",
    ],
)
def test_a_hostile_line_is_scanned_in_linear_time(line):
    import time

    started = time.perf_counter()
    missing_sections(f"{line}\nnext\n{line}\n")

    assert time.perf_counter() - started < 0.5


def test_a_closing_run_of_hashes_must_be_set_off_by_a_blank():
    assert [s.title for s in split_sections("## Verification ##\ntext\n")] == [
        "Verification"
    ]
    assert [s.title for s in split_sections("## Verification#\ntext\n")] == [
        "Verification#"
    ]
    assert next(s.title for s in split_sections("## ##\ntext\n")) == ""
