"""Section lint for the body of a declarative ``SKILL.md``.

A skill that is only a numbered list of steps is a list of suggestions: a model
follows it until following it gets inconvenient. The skills that hold up in
production add three things around the steps, and this module checks for them:

* **clarification** — what must be settled *before* starting, so the agent asks
  instead of inferring from context;
* **rationalizations** — the shortcuts the agent will be tempted to take, each
  with the reason it is refused, so the excuse is answered in advance;
* **verification** — the evidence that proves the work is finished, so "the
  command succeeded" is not accepted as "it works".

The check is structural and deterministic: it reads headings, never meaning, so
it cannot judge whether a section is *good* — only whether it is there and says
something. It is pure text processing (no I/O, no model), shared by the loader
that warns about hand-written skills and by the proposer that refuses to write a
generated skill without them.

A section is a heading of level 1 to 3 outside a fenced code block. A heading
counts toward a required section when its title, ignoring case, numbering,
emphasis and trailing punctuation, begins with ``clarif``, ``rationali`` (both
spellings) or ``verif``. A section with a heading and nothing under it does not
count.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

__all__ = [
    "REQUIRED_SECTIONS",
    "SkillSection",
    "missing_sections",
    "split_sections",
]

#: The three sections a production skill carries, in the order they are reported.
REQUIRED_SECTIONS: Final[tuple[str, ...]] = (
    "clarification",
    "rationalizations",
    "verification",
)

#: Title prefix that makes a heading count as each required section.
_PREFIXES: Final[dict[str, str]] = {
    "clarif": "clarification",
    "rationali": "rationalizations",
    "verif": "verification",
}

_LEADING_NUMBER = re.compile(r"^\d+[.)]?\s*")
_MARKUP = re.compile(r"[*_`]")


@dataclass(frozen=True)
class SkillSection:
    """One part of a skill body, from a heading to the next heading.

    Attributes:
        title: The heading text as written (empty for text before the first
            heading).
        key: The required section this heading counts as, or ``None``.
        level: Heading level (1 to 3); ``0`` for text before the first heading.
        start: Index of the heading line (0-based, in ``body.splitlines()``).
        end: Index one past the last line of the section, up to the next
            heading of any level.
    """

    title: str
    key: str | None
    level: int
    start: int
    end: int


def _key_for(title: str) -> str | None:
    """Which required section a heading title counts as, if any."""
    text = _LEADING_NUMBER.sub("", _MARKUP.sub("", title)).strip().lower()
    text = text.lstrip("([{ ").rstrip(":.-– ")
    for prefix, key in _PREFIXES.items():
        if text.startswith(prefix):
            return key
    return None


def _heading(line: str) -> tuple[int, str] | None:
    """``(level, title)`` when ``line`` is a heading of level 1 to 3.

    Scanned by hand, in a single pass: a skill file is text someone else wrote,
    and a pattern such as ``(.*?)[ \\t]*$`` backtracks quadratically on a heading
    followed by a long run of blanks, which would stall every catalog refresh.
    """
    body = line.lstrip(" ")
    if len(line) - len(body) > 3:
        return None
    level = len(body) - len(body.lstrip("#"))
    if not 1 <= level <= 3:
        return None
    rest = body[level:]
    if not rest or rest[0] not in " \t":
        return None
    title = rest.strip(" \t")
    # An optional closing run of hashes, which must be set off by a blank.
    unhashed = title.rstrip("#")
    if unhashed != title and (not unhashed or unhashed[-1] in " \t"):
        title = unhashed.rstrip(" \t")
    return level, title


def _fence(line: str) -> tuple[str, int, str] | None:
    """``(character, length, rest)`` when ``line`` opens or closes a code fence."""
    body = line.lstrip(" ")
    if len(line) - len(body) > 3 or not body or body[0] not in "`~":
        return None
    char = body[0]
    run = len(body) - len(body.lstrip(char))
    if run < 3:
        return None
    return char, run, body[run:]


def _headings(lines: list[str]) -> list[tuple[int, int, str]]:
    """``(line index, level, title)`` of every heading outside a code fence."""
    found: list[tuple[int, int, str]] = []
    fence: tuple[str, int] | None = None
    for index, line in enumerate(lines):
        marker = _fence(line)
        if fence is not None:
            if (
                marker is not None
                and marker[0] == fence[0]
                and marker[1] >= fence[1]
                and not marker[2].strip(" \t")
            ):
                fence = None
            continue
        if marker is not None and not (marker[0] == "`" and "`" in marker[2]):
            fence = (marker[0], marker[1])
            continue
        heading = _heading(line)
        if heading is not None:
            found.append((index, heading[0], heading[1]))
    return found


def split_sections(body: str) -> list[SkillSection]:
    """Cut a skill body into sections that cover it without gaps or overlaps.

    Args:
        body: The Markdown after the frontmatter.

    Returns:
        The sections in order. Text before the first heading is a section with
        ``level`` 0 and no title. An empty body has none.
    """
    lines = body.splitlines()
    if not lines:
        return []
    headings = _headings(lines)
    sections: list[SkillSection] = []
    if not headings or headings[0][0] > 0:
        first = headings[0][0] if headings else len(lines)
        sections.append(SkillSection("", None, 0, 0, first))
    for position, (index, level, title) in enumerate(headings):
        end = headings[position + 1][0] if position + 1 < len(headings) else len(lines)
        sections.append(SkillSection(title, _key_for(title), level, index, end))
    return sections


def missing_sections(body: str) -> tuple[str, ...]:
    """The required sections a skill body lacks, in :data:`REQUIRED_SECTIONS` order.

    A heading counts only when something follows it: its own text, or a
    subsection under it (a deeper heading before the next heading of the same
    or a higher level).
    """
    lines = body.splitlines()
    sections = split_sections(body)
    present: set[str] = set()
    for position, section in enumerate(sections):
        if section.key is None or section.key in present:
            continue
        family_end = section.end
        for later in sections[position + 1 :]:
            if later.level <= section.level:
                break
            family_end = later.end
        if any(line.strip() for line in lines[section.start + 1 : family_end]):
            present.add(section.key)
    return tuple(key for key in REQUIRED_SECTIONS if key not in present)
