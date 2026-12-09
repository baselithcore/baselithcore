"""Bounded reflective mutation: small edits, enforced by code.

An unconstrained "improve this" rewrite loses the parent's accumulated
structure and makes lineage analysis meaningless. The mutator asks the
model to *reflect* on the parent's concrete failures and return a complete
revision changing at most N lines — and then verifies that bound with a
real diff. The prompt requests the limit; the code enforces it. Oversized,
empty, or identical outputs are rejected, never trimmed.

Lines are a poor measure alone: one line can be 100 KB, and a diff counts it as
one. A caller that cannot accept an unbounded edit passes ``max_changed_bytes``
as well, and the same diff is measured in bytes.
"""

from __future__ import annotations

import difflib
from collections.abc import Awaitable, Callable
from typing import Final

from baselith.core.observability.logging import get_logger
from baselith.core.optimization.evolution.types import Candidate

logger = get_logger(__name__)

__all__ = ["ReflectiveMutator"]

#: Cap on failure notes folded into the reflection prompt.
_MAX_FAILURE_NOTES: Final[int] = 5
#: Cap on characters kept per failure note.
_MAX_NOTE_CHARS: Final[int] = 200

_PROMPT_TEMPLATE: Final[str] = (
    "You are refining a text artifact through one small, targeted edit.\n\n"
    "CURRENT VERSION:\n{content}\n\n"
    "OBSERVED FAILURES (address these):\n{failures}\n\n"
    "Return the COMPLETE revised text, changing AT MOST {max_lines} lines "
    "compared to the current version. Keep everything else verbatim. "
    "Output only the revised text, with no commentary or code fences."
)


def _diff_size(parent: str, child: str) -> tuple[int, int]:
    """Changed ``(lines, bytes)`` between two texts (a replacement counts once).

    Lines: a replaced line counts once, insertions and deletions per line.
    Bytes: for each changed block, the UTF-8 size of the larger side.
    """
    before, after = parent.splitlines(), child.splitlines()
    matcher = difflib.SequenceMatcher(a=before, b=after, autojunk=False)
    lines = size = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        lines += max(i2 - i1, j2 - j1)
        old = sum(len(line.encode("utf-8")) for line in before[i1:i2])
        new = sum(len(line.encode("utf-8")) for line in after[j1:j2])
        size += max(old, new)
    return lines, size


def _changed_lines(parent: str, child: str) -> int:
    """Count changed lines between two texts (replace counts once)."""
    return _diff_size(parent, child)[0]


def _compact_failures(
    failures: list[str], frame: Callable[[list[str]], str] | None = None
) -> str:
    """Fold failure notes into a bounded block for the prompt.

    The notes are cut to :data:`_MAX_NOTE_CHARS` first. ``frame`` then renders
    them: a caller whose notes are another party's text uses it to mark them as
    data, after the cut so that no marker is ever cut in half.
    """
    notes = [
        note[:_MAX_NOTE_CHARS] for note in failures[:_MAX_FAILURE_NOTES] if note.strip()
    ]
    if not notes:
        return "- (no failure details available)"
    if frame is not None:
        return frame(notes)
    return "\n".join(f"- {note}" for note in notes)


class ReflectiveMutator:
    """Produce bounded child revisions of a candidate via an LLM callable.

    Args:
        generate: Async text generator ``prompt -> completion`` (typically
            an LLM-service adapter; tests pass a fake).
        max_changed_lines: Maximum lines the child may differ from the
            parent by, verified with :mod:`difflib` — a replaced line
            counts once, insertions and deletions count per line.
        max_changed_bytes: Maximum UTF-8 bytes the changed blocks may hold
            (the larger side of each), from the same diff. ``None`` leaves the
            bytes unbounded, as before.
        frame_failures: Renders the (already bounded) failure notes into the
            prompt. ``None`` is a plain bullet list. Pass a framer when the
            notes are untrusted text, to mark them as data.
    """

    def __init__(
        self,
        generate: Callable[[str], Awaitable[str]],
        *,
        max_changed_lines: int = 20,
        max_changed_bytes: int | None = None,
        frame_failures: Callable[[list[str]], str] | None = None,
    ) -> None:
        if max_changed_lines < 1:
            raise ValueError("max_changed_lines must be >= 1")
        if max_changed_bytes is not None and max_changed_bytes < 1:
            raise ValueError("max_changed_bytes must be >= 1")
        self._generate = generate
        self._max_changed_lines = max_changed_lines
        self._max_changed_bytes = max_changed_bytes
        self._frame_failures = frame_failures

    async def mutate(self, parent: Candidate, failures: list[str]) -> str | None:
        """Generate one bounded revision of ``parent``.

        Args:
            parent: The candidate to revise.
            failures: Compacted notes on where the parent scored worst.

        Returns:
            The complete child text, or ``None`` when the generation is
            empty, identical to the parent, or exceeds the changed-line or
            changed-byte bound (each rejection is logged).
        """
        prompt = _PROMPT_TEMPLATE.format(
            content=parent.content,
            failures=_compact_failures(failures, self._frame_failures),
            max_lines=self._max_changed_lines,
        )
        child = await self._generate(prompt)
        if not child or not child.strip():
            logger.warning(
                "reflective_mutation_rejected parent=%s reason=empty", parent.id
            )
            return None
        if child == parent.content:
            logger.warning(
                "reflective_mutation_rejected parent=%s reason=identical",
                parent.id,
            )
            return None
        changed, changed_bytes = _diff_size(parent.content, child)
        if changed > self._max_changed_lines:
            logger.warning(
                "reflective_mutation_rejected parent=%s reason=over_bound "
                "changed=%d max=%d",
                parent.id,
                changed,
                self._max_changed_lines,
            )
            return None
        if self._max_changed_bytes is not None and (
            changed_bytes > self._max_changed_bytes
        ):
            logger.warning(
                "reflective_mutation_rejected parent=%s reason=over_bytes "
                "changed_bytes=%d max=%d",
                parent.id,
                changed_bytes,
                self._max_changed_bytes,
            )
            return None
        return child
