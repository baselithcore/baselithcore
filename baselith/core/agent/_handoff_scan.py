"""Acting on what the scan finds in a hand-off: quarantine a paragraph, withhold an output.

Split out of :mod:`baselith.core.agent._handoff`. A paragraph is a run of non-blank
lines; the pieces rejoin to the text exactly, and nothing here uses a pattern
that can backtrack: the text is another agent's.
"""

from __future__ import annotations

from typing import Final

from baselith.core.guardrails.indirect import (
    IndirectFindingKind,
    IndirectInjectionScanner,
)
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = ["actionable_kinds", "paragraphs", "quarantine", "withhold"]

#: Finding kinds that carry an instruction or an exfiltration channel. The
#: others (invisible characters, comments, hidden CSS) are removed by the
#: sanitiser and say nothing about what the text asks the model to do.
_ACTIONABLE: Final = frozenset(
    {IndirectFindingKind.AI_DIRECTIVE, IndirectFindingKind.EXFIL_LINK}
)
_SCANNER: Final = IndirectInjectionScanner()


def paragraphs(text: str) -> list[tuple[str, bool]]:
    """Split ``text`` into ``(chunk, is_paragraph)`` pieces that rejoin to it exactly.

    A paragraph is a maximal run of non-blank lines; the blank lines between
    paragraphs are kept verbatim as chunks of their own. One pass over the
    lines, no pattern that can backtrack: the text is another agent's.
    """
    chunks: list[tuple[str, bool]] = []
    current: list[str] = []
    blanks: list[str] = []
    for line in text.splitlines(keepends=True):
        if line.strip():
            if blanks:
                chunks.append(("".join(blanks), False))
                blanks = []
            current.append(line)
        else:
            if current:
                chunks.append(("".join(current), True))
                current = []
            blanks.append(line)
    if current:
        chunks.append(("".join(current), True))
    if blanks:
        chunks.append(("".join(blanks), False))
    return chunks


def actionable_kinds(text: str) -> list[str]:
    """Names of the instruction-or-exfiltration kinds the scanner finds in ``text``."""
    kinds = _SCANNER.scan(text).kinds() & _ACTIONABLE
    return sorted(kind.value for kind in kinds)


def quarantine(text: str, *, source: str) -> str:
    """Replace each paragraph the scan flags with a one-line marker."""
    out: list[str] = []
    withheld: set[str] = set()
    count = 0
    for chunk, is_paragraph in paragraphs(text):
        kinds = actionable_kinds(chunk) if is_paragraph else []
        if not kinds:
            out.append(chunk)
            continue
        withheld.update(kinds)
        count += 1
        stripped = chunk.rstrip()
        out.append(
            f"[… paragraph withheld: it carried an instruction addressed to the "
            f"model ({', '.join(kinds)}) …]{chunk[len(stripped) :]}"
        )
    if count:
        logger.warning(
            "handoff_directive_withheld source=%s kinds=%s paragraphs=%d",
            source,
            sorted(withheld),
            count,
        )
    return "".join(out)


def withhold(text: str, *, source: str) -> str:
    """Replace the whole output by a marker when the scan flags any of it."""
    kinds = actionable_kinds(text)
    if not kinds:
        return text
    logger.warning(
        "handoff_directive_withheld source=%s kinds=%s paragraphs=all",
        source,
        kinds,
    )
    return (
        "[… output withheld: it carried an instruction addressed to the "
        f"model ({', '.join(kinds)}) …]"
    )
