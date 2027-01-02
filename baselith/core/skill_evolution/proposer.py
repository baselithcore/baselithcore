"""Skill proposer: compiles recurring wiki patterns into SKILL.md drafts.

The LLM is an injected async callable (prompt -> full ``SKILL.md`` text),
never a hard dependency: callers wire it to the model service, tests mock
it. Malformed generations are dropped without touching disk or pattern
state — "model proposes, code disposes". So are generations that carry an
instruction aimed at the model that will read them, a hidden or exfiltrating
construct, or more bytes than the budget (see
:mod:`baselith.core.skill_evolution.vetting`); their source patterns go on
cooldown like a gate rejection.

The proposer only STAGES the draft, outside the catalog; it never changes
pattern status and never publishes. Publishing is the gate's job, after the
gate accepts the skill and, for a new skill, a person approves it (see
:meth:`baselith.core.skill_evolution.service.SkillEvolutionService.evolve`).
A rejected proposal keeps its knowledge, but its source patterns go on a
cooldown (:meth:`SkillProposer.record_rejection`) so the same broken
synthesis is not re-proposed — and re-validated at real eval cost — on
every cycle.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Final

from baselith.core.observability.logging import get_logger
from baselith.core.plugins.declarative import split_frontmatter
from baselith.core.plugins.skill_lint import missing_sections, split_sections
from baselith.core.skill_evolution.store import PatternStore
from baselith.core.skill_evolution.types import (
    Pattern,
    PatternKind,
    PatternStatus,
    SkillProposal,
)
from baselith.core.skill_evolution.vetting import (
    DEFAULT_MAX_BODY_BYTES,
    frame_failure_notes,
    frame_patterns,
    generated_skill_problem,
)
from baselith.core.skill_evolution.writer import ManagedSkillWriter

logger = get_logger(__name__)

__all__ = ["SkillProposer"]

#: The kinds a skill is compiled from: how a task fails and how it is done
#: well. A ``refinement`` lesson is about editing a configuration, written for
#: the authors of a later refinement, so it never becomes a skill.
_SKILL_KINDS: Final = (PatternKind.FAILURE_MODE, PatternKind.STRATEGY)

_INSTRUCTIONS = """\
You are compiling recurring agent execution patterns into one reusable skill.

Write a complete SKILL.md document and output NOTHING else:
- YAML frontmatter between two '---' lines with exactly two keys:
  'name' (lowercase kebab-case, max 80 chars) and
  'description' (one sentence, max 200 chars).
- Then a Markdown body with concrete, actionable instructions that prevent
  the failure modes and apply the strategies listed below. Organise it under
  these three headings, each followed by real content:
  '## Clarification' — what must be settled before starting, and the instruction
  to stop and ask when it is not clear rather than infer it;
  '## Rationalizations' — the shortcuts an agent will be tempted to take here,
  each with the reason it is refused;
  '## Verification' — the evidence that proves the work is finished.
  Put the procedure itself under any further headings you need.
"""


class SkillProposer:
    """Select ripe patterns and synthesize a managed skill from them."""

    def __init__(
        self,
        store: PatternStore,
        writer: ManagedSkillWriter,
        *,
        generate: Callable[[str], Awaitable[str]],
        min_occurrences: int = 2,
        max_patterns: int = 5,
        rejection_cooldown_seconds: float = 86_400.0,
        now: Callable[[], float] = time.time,
        require_sections: bool = True,
        max_changed_lines: int = 20,
        max_sections_changed: int = 2,
        max_changed_bytes: int = 4_096,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    ) -> None:
        """Initialize the proposer.

        Args:
            store: Wiki pattern store to read candidates from.
            writer: Managed-skill writer receiving accepted drafts.
            generate: Async LLM callable ``prompt -> SKILL.md text``.
            min_occurrences: A pattern must recur at least this many times
                before it is worth compiling into a skill.
            max_patterns: Cap on patterns folded into one proposal.
            rejection_cooldown_seconds: How long a pattern that fed a
                gate-rejected proposal is excluded from new proposals.
                Without a cooldown the same broken synthesis is re-proposed
                (and re-validated, at real eval cost) forever.
            now: Clock override (tests).
            require_sections: Drop a generated skill that lacks a clarification,
                a rationalizations or a verification section (see
                :mod:`baselith.core.plugins.skill_lint`), before anything is
                written. A skill without them is a list of suggestions; one a
                model wrote on its own is not worth keeping in that form. Pass
                ``False`` to accept any body. A revision of an existing skill
                may never lose a section it has.
            max_changed_lines: How many lines a revision of an existing skill
                may change, verified with a diff. A skill that already exists
                is never replaced by a freshly generated document: one
                unlucky generation would discard what earlier cycles proved.
            max_sections_changed: How many sections (by heading) a revision
                may add, remove or change.
            max_changed_bytes: How many UTF-8 bytes the changed lines of a
                revision may hold. The line bound alone lets one line of any
                length through as "one line".
            max_body_bytes: The most a generated skill body may weigh, new or
                revised.
        """
        if max_changed_lines < 1:
            raise ValueError("max_changed_lines must be >= 1")
        if max_sections_changed < 1:
            raise ValueError("max_sections_changed must be >= 1")
        if max_changed_bytes < 1 or max_body_bytes < 1:
            raise ValueError("max_changed_bytes and max_body_bytes must be >= 1")
        self._store = store
        self._writer = writer
        self._generate = generate
        self._min_occurrences = min_occurrences
        self._max_patterns = max_patterns
        self._rejection_cooldown = rejection_cooldown_seconds
        self._now = now
        self._require_sections = require_sections
        self._max_changed_lines = max_changed_lines
        self._max_sections_changed = max_sections_changed
        self._max_changed_bytes = max_changed_bytes
        self._max_body_bytes = max_body_bytes
        #: pattern id -> rejection timestamp (in-process rejected-edit buffer)
        self._rejected_at: dict[str, float] = {}

    def record_rejection(self, pattern_ids: list[str]) -> None:
        """Put the source patterns of a rejected proposal on cooldown."""
        stamp = self._now()
        for pattern_id in pattern_ids:
            self._rejected_at[pattern_id] = stamp

    def _cooling_down(self, pattern_id: str) -> bool:
        rejected_at = self._rejected_at.get(pattern_id)
        if rejected_at is None:
            return False
        if self._now() - rejected_at >= self._rejection_cooldown:
            del self._rejected_at[pattern_id]
            return False
        return True

    async def propose(self) -> SkillProposal | None:
        """Run one propose step: select patterns, generate, validate, stage.

        Returns:
            The staged proposal (source pattern ids attached, statuses
            untouched), or None when no pattern is ripe or the generation
            is malformed, unsafe or unwritable — nothing is staged in that
            case. A staged proposal is in no catalog: the gate publishes it.
        """
        candidates = await self._select_candidates()
        if not candidates:
            return None

        prompt = f"{_INSTRUCTIONS}\n{self._render_context(candidates)}"
        try:
            generated = await self._generate(prompt)
        except Exception as exc:
            logger.warning("Skill generation failed: %s", exc)
            return None

        draft = self._parse(generated, candidates)
        if draft is None:
            return None
        problem = generated_skill_problem(draft, max_body_bytes=self._max_body_bytes)
        if problem is not None:
            logger.warning("Generated skill '%s' dropped: %s", draft.name, problem)
            self.record_rejection(draft.source_pattern_ids)
            return None

        try:
            existing = await self._writer.read_body(draft.name)
        except Exception as exc:
            # An unreadable existing skill (a torn or hand-edited file) is left
            # alone: replacing what cannot even be read would destroy it.
            logger.warning(
                "Existing skill '%s' cannot be read, leaving it as it is: %s",
                draft.name,
                exc,
            )
            return None
        if existing is None:
            return await self._create(draft)
        return await self._revise(draft, existing, candidates)

    async def _create(self, proposal: SkillProposal) -> SkillProposal | None:
        """Stage a skill that does not exist yet, if it carries the sections."""
        if self._require_sections:
            missing = missing_sections(proposal.body)
            if missing:
                logger.warning(
                    "Generated skill '%s' lacks the %s section(s), dropping",
                    proposal.name,
                    ", ".join(missing),
                )
                return None
        try:
            # Staged, not written: the catalog does not see it until the gate
            # accepts it. A skill that appeared since the check is never
            # replaced by a generated document.
            await self._writer.stage(proposal)
        except (ValueError, OSError) as exc:
            logger.warning("Generated skill rejected by writer: %s", exc)
            return None
        return proposal

    async def _revise(
        self, draft: SkillProposal, existing: str, sources: list[Pattern]
    ) -> SkillProposal | None:
        """Turn a colliding generation into a bounded edit of the existing skill.

        The draft only revealed that the name is taken; it is discarded. The
        existing body goes back to the model with the failures to address and a
        limit on how much it may change, and the limit is checked by code:
        lines changed (a diff), sections touched, no section lost, no line
        endings rewritten. Anything else leaves the skill exactly as it was.
        """
        from baselith.core.optimization.evolution.mutation import ReflectiveMutator
        from baselith.core.optimization.evolution.types import Candidate

        if await self._writer.has_staged(draft.name):
            # Most likely waiting for a person: one revision at a time, and no
            # model call for another that could not be staged.
            logger.info("A revision of skill '%s' is staged already", draft.name)
            self.record_rejection(draft.source_pattern_ids)
            return None
        mutator = ReflectiveMutator(
            self._generate,
            max_changed_lines=self._max_changed_lines,
            max_changed_bytes=self._max_changed_bytes,
            frame_failures=frame_failure_notes,
        )
        notes = [f"{p.title}: {p.summary}" for p in sources]
        try:
            child = await mutator.mutate(Candidate(content=existing), notes)
        except Exception as exc:
            logger.warning("Skill revision generation failed: %s", exc)
            return None
        if child is None:
            return None
        problem = self._revision_problem(existing, child)
        if problem is not None:
            logger.warning("Revision of skill '%s' rejected: %s", draft.name, problem)
            return None
        unsafe = generated_skill_problem(
            SkillProposal(name=draft.name, description=draft.description, body=child),
            max_body_bytes=self._max_body_bytes,
        )
        if unsafe is not None:
            logger.warning("Revision of skill '%s' dropped: %s", draft.name, unsafe)
            self.record_rejection(draft.source_pattern_ids)
            return None
        try:
            # ``expected_body`` makes the staging conditional on the skill still
            # being what the model was shown: a revision accepted while this
            # one was being generated is never silently overwritten. The live
            # skill is not touched until the gate publishes the candidate.
            await self._writer.stage_revision(
                draft.name,
                child,
                source_pattern_ids=draft.source_pattern_ids,
                expected_body=existing,
            )
            description = await self._writer.read_description(draft.name)
        except Exception as exc:
            logger.warning("Revised skill rejected by writer: %s", exc)
            return None
        return SkillProposal(
            name=draft.name,
            description=description or draft.description,
            body=child,
            source_pattern_ids=draft.source_pattern_ids,
        )

    def _revision_problem(self, parent: str, child: str) -> str | None:
        """Why a revision may not be written, or ``None`` when it may."""
        if "\r" in child and "\r" not in parent:
            return "it rewrote the line endings"
        changed = _changed_sections(parent, child)
        if changed == 0:
            return "it changes nothing but whitespace"
        if changed > self._max_sections_changed:
            return (
                f"it touches {changed} sections, at most "
                f"{self._max_sections_changed} may change"
            )
        if self._require_sections:
            lost = set(missing_sections(child)) - set(missing_sections(parent))
            if lost:
                return f"it drops the {', '.join(sorted(lost))} section"
        return None

    async def _select_candidates(self) -> list[Pattern]:
        # One listing per kind, in the store: a kind that is not skill material
        # must not use up the limit of the ones that are.
        patterns: list[Pattern] = []
        for kind in _SKILL_KINDS:
            patterns += await self._store.list_patterns(
                kind=kind, status=PatternStatus.CANDIDATE, limit=self._max_patterns
            )
        patterns.sort(key=lambda p: (p.occurrences, p.updated_at), reverse=True)
        return [
            p
            for p in patterns[: self._max_patterns]
            if p.occurrences >= self._min_occurrences and not self._cooling_down(p.id)
        ]

    def _render_context(self, patterns: list[Pattern]) -> str:
        """Render the selected patterns as the generation context block.

        The patterns are text distilled from other people's requests: they go
        in bounded, cleaned and inside the untrusted envelope.
        """
        return frame_patterns(patterns)

    def _parse(self, generated: str, sources: list[Pattern]) -> SkillProposal | None:
        """Parse and validate a generated SKILL.md; None when malformed."""
        try:
            front, body = split_frontmatter(generated.strip())
            proposal = SkillProposal(
                name=str(front.get("name", "")),
                description=str(front.get("description", "")),
                body=body,
                source_pattern_ids=[p.id for p in sources],
            )
        except Exception as exc:
            logger.warning("Generated skill is malformed, dropping: %s", exc)
            return None
        return proposal


def _section_texts(body: str) -> dict[str, str]:
    """The text of each section of a skill body, keyed by heading title."""
    lines = body.splitlines()
    texts: dict[str, str] = {}
    for section in split_sections(body):
        chunk = "\n".join(lines[section.start : section.end])
        texts[section.title] = (texts.get(section.title, "") + chunk + "\n").strip()
    return texts


def _changed_sections(parent: str, child: str) -> int:
    """How many sections were added, removed or changed between two bodies."""
    before, after = _section_texts(parent), _section_texts(child)
    return sum(
        1
        for title in before.keys() | after.keys()
        if before.get(title) != after.get(title)
    )
