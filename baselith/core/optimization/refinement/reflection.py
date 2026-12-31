"""After adoption: what each edit did, and the one lesson worth keeping.

Selection compares results with the bundles hidden, so "this bundle was
adopted" says which result read best and nothing about which edit caused it.
The reflector therefore reads the whole record — rejected candidates included
— and attributes an effect per edited component, with ``confounded`` as the
honest verdict whenever several things changed at once or a single run stands
behind the difference.

The record is then held against what actually happened: an edit judged to
have helped while nothing adopted it is the reflector disagreeing with the
composer and the selection, and is recorded as ``confounded``.

A lesson is kept only when code can see support for it: every field present,
at least one edit judged to have helped or hurt (a lesson resting only on
confounded entries is a guess), and nothing in its text that addresses the
model that will read it later. A kept lesson becomes a
:class:`~baselith.core.skill_evolution.types.Pattern`, so it lands in the same
tenant-scoped wiki that the skill-evolution loop reads, and later refinements
are shown it as a hypothesis to re-check.
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Mapping, Sequence
from typing import Final

from baselith.core.guardrails.indirect import IndirectInjectionScanner
from baselith.core.observability.logging import get_logger
from baselith.core.optimization.refinement.rendering import (
    Evidence,
    frame,
    render_bundle,
    render_candidates,
    render_probes,
)
from baselith.core.optimization.refinement.stages import Author
from baselith.core.optimization.refinement.types import (
    Lesson,
    Probe,
    Reflection,
    Surface,
    Verdict,
)
from baselith.core.orchestration.tool_output import UNTRUSTED_OUTPUT_SYSTEM_RULE
from baselith.core.prompts.catalog import resolve_catalog_prompt
from baselith.core.skill_evolution.store import PatternStore
from baselith.core.skill_evolution.types import (
    EvidenceRef,
    Pattern,
    PatternKind,
    PatternStatus,
)
from baselith.core.utils.text_canon import canonical_key

logger = get_logger(__name__)

__all__ = [
    "consistent_with_adoption",
    "lesson_pattern",
    "prior_lessons",
    "reflect",
    "supported_lesson",
]

_SCANNER: Final = IndirectInjectionScanner()
#: Verdicts that show an edit changed what the agent did.
_DECISIVE: Final = frozenset({Verdict.HELPED, Verdict.HURT})
#: Characters kept of a lesson's fields when it is stored.
_MAX_TITLE_CHARS: Final = 200
_MAX_SUMMARY_CHARS: Final = 1_000
_MAX_EVIDENCE_NOTE_CHARS: Final = 500
#: Characters of one earlier lesson shown to a proposer.
_MAX_LESSON_CHARS: Final = 1_200


async def reflect(
    author: Author,
    surface: Surface,
    *,
    task: str,
    base: Mapping[str, str],
    base_probes: Sequence[Probe],
    pool: Sequence[Evidence],
    adoption: str,
) -> Reflection | None:
    """Ask for the per-edit record and the lesson; ``None`` when the model fails.

    Args:
        author: The stage author (its model settings and call counter are used).
        surface: The editable surface, for rendering the base bundle.
        task: The work the refinement ran on.
        base: The bundle the refinement started from.
        base_probes: The runs of ``base``.
        pool: Every proposal and composition with its run.
        adoption: Which result was delivered, and the selector's reason.

    Returns:
        The reflection as the model gave it. Run it through
        :func:`supported_lesson` before keeping the lesson.
    """
    limit = author.max_chars
    try:
        prompt = resolve_catalog_prompt(
            "refinement_reflect",
            {
                "untrusted_rule": UNTRUSTED_OUTPUT_SYSTEM_RULE,
                "task": frame(task, source="task", max_chars=limit),
                "bundle": render_bundle(
                    surface, base, source="configuration", max_chars=limit
                ),
                "evidence": render_probes(base_probes, max_chars=limit),
                "candidates": render_candidates(pool, max_chars=limit),
                "adoption": frame(adoption, source="adoption", max_chars=limit),
            },
        )
        reflection: Reflection = await author.ask(prompt, Reflection, retries=1)
    except Exception as exc:  # the record is an extra: the decision stands
        logger.warning("refinement_reflection_failed error_type=%s", type(exc).__name__)
        return None
    return reflection


def consistent_with_adoption(
    reflection: Reflection, *, adopted: Collection[str]
) -> Reflection:
    """Hold each verdict against what the refinement adopted.

    ``helped`` on a component the adopted configuration did not change means
    the composer or the blind selection saw the same runs and did not keep the
    edit. Two readings of one record that disagree are not evidence that the
    edit works, so the entry becomes ``confounded``. ``hurt`` needs no such
    check: an edit that hurt is expected to be left out.

    Args:
        reflection: The reflection as the model gave it.
        adopted: The components the adopted configuration changed.

    Returns:
        The reflection with unsupported ``helped`` entries downgraded.
    """
    edits = [
        row.model_copy(
            update={
                "verdict": Verdict.CONFOUNDED,
                "observed": f"{row.observed} [judged helped, not adopted]".strip(),
            }
        )
        if row.verdict is Verdict.HELPED and _plain(row.component) not in adopted
        else row
        for row in reflection.edits
    ]
    return reflection.model_copy(update={"edits": edits})


def _plain(name: str) -> str:
    """A component name without the quoting a model puts around it."""
    return name.strip().strip("`'\"").strip()


def supported_lesson(reflection: Reflection) -> Lesson | None:
    """The reflection's lesson when the record supports it, else ``None``.

    Dropped when a field is empty, when no edit was judged to have helped or
    hurt, or when the text is flagged by the indirect-injection scan: a lesson
    is read by later models and has no reason to address them.
    """
    lesson = reflection.lesson
    if lesson is None:
        return None
    fields = (lesson.cue, lesson.lesson, lesson.evidence)
    if not all(field.strip() for field in fields):
        return None
    if not any(row.verdict in _DECISIVE for row in reflection.edits):
        logger.info("refinement_lesson_dropped reason=no_decisive_edit")
        return None
    if any(_SCANNER.scan(field).is_suspicious for field in fields):
        logger.warning("refinement_lesson_dropped reason=flagged_text")
        return None
    return lesson


def lesson_pattern(lesson: Lesson) -> Pattern:
    """The wiki pattern a lesson is stored as.

    The fingerprint is a hash of the canonical cue and lesson, so the same
    lesson learned again merges into one pattern with a higher occurrence
    count instead of piling up.
    """
    key = f"{canonical_key(lesson.cue)}\x1f{canonical_key(lesson.lesson)}"
    return Pattern(
        fingerprint="refine-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16],
        kind=PatternKind.REFINEMENT,
        title=lesson.cue.strip()[:_MAX_TITLE_CHARS],
        summary=lesson.lesson.strip()[:_MAX_SUMMARY_CHARS],
        evidence=[
            EvidenceRef(
                note=(
                    f"configuration refinement ({lesson.confidence.value} "
                    f"confidence): {lesson.evidence.strip()}"
                )[:_MAX_EVIDENCE_NOTE_CHARS]
            )
        ],
    )


async def prior_lessons(
    store: PatternStore | None, *, limit: int = 5, min_observations: int = 1
) -> str:
    """Earlier refinement lessons, framed as data for a proposer; ``""`` if none.

    Only patterns of the ``refinement`` kind are read: the wiki's failure
    modes and answer strategies describe how to do a task, not how to edit a
    configuration. Promoted lessons come first, then the candidates learned at
    least ``min_observations`` times, most-observed first; retired ones are
    never shown. A store that fails is logged and treated as empty: lessons
    are an upgrade to a proposal, never a condition for one.
    """
    if store is None:
        return ""
    try:
        promoted = await store.list_patterns(
            kind=PatternKind.REFINEMENT, status=PatternStatus.PROMOTED, limit=limit
        )
        candidates = await store.list_patterns(
            kind=PatternKind.REFINEMENT, status=PatternStatus.CANDIDATE, limit=limit
        )
    except Exception as exc:  # the store is optional context, not a dependency
        logger.warning(
            "refinement_prior_lessons_unavailable error_type=%s", type(exc).__name__
        )
        return ""
    observed = [p for p in candidates if p.occurrences >= min_observations]
    return "\n\n".join(
        f"Lesson (observed {pattern.occurrences}x):\n"
        + frame(
            f"When: {pattern.title}\nDo: {pattern.summary}",
            source=f"lesson:{pattern.id}",
            max_chars=_MAX_LESSON_CHARS,
        )
        for pattern in [*promoted, *observed][:limit]
    )
