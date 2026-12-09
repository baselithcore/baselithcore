"""Validation gate for evolved skills.

The loop's key invariant lives here: a skill version that does not beat
the previous best validation score never reaches the catalog, but the wiki
(pattern store) is never touched — knowledge persists even when the skill
built from it regresses. The validator is an injected async callable
(``skill_name -> score``); production callers can adapt
``baselith/core/evaluation/regression_runner.py``.

A candidate is judged while it is *staged* (see
:mod:`baselith.core.skill_evolution.staging`): outside the catalog, so no tenant
reads it while it is scored or while a person decides about it, and a rejected
one is deleted — a first version included, which has no earlier version to
restore. Only :meth:`SkillGate.publish` moves an accepted candidate into the
catalog. A version written straight into the catalog (the older flow) is still
reviewed, and rolled back, or removed when it was a first version.

Failure posture is strictly fail-closed: a raising validator REJECTS the
version under review (best score untouched) — including the very first version
of a skill, which would otherwise slip through unvalidated — and so does a
score that is not a finite number. A first version must also reach a real
minimum score: with no earlier version to beat, "anything above nothing" would
accept a skill that scored zero.
"""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable

from baselith.core.observability.logging import get_logger
from baselith.core.skill_evolution.types import FitnessVector, GateDecision
from baselith.core.skill_evolution.writer import ManagedSkillWriter

logger = get_logger(__name__)

__all__ = ["DEFAULT_MIN_FIRST_SCORE", "SkillGate"]

#: A validator returns either a scalar score or a multi-objective
#: :class:`FitnessVector` (scalarized for the gate comparison).
ValidateFn = Callable[[str], Awaitable[float | FitnessVector]]

#: The score a skill with no earlier version has to reach. Later versions are
#: held to the best score of the one before them, which is at least this.
DEFAULT_MIN_FIRST_SCORE = 0.5


async def _audit_gate(
    event: str, skill_name: str, details: dict[str, object], *, success: bool
) -> None:
    """Record the gate decision on the audit trail (never raises)."""
    try:
        from baselith.core.observability.audit import AuditEventType, get_audit_logger

        await get_audit_logger().log(
            AuditEventType(event),
            resource=skill_name,
            action="skill_evolution.gate",
            details=details,
            success=success,
        )
    except Exception:  # pragma: no cover - observability must not break gates
        logger.debug("skill_gate_audit_failed", exc_info=True)


class SkillGate:
    """Accept or reject a candidate version of a managed skill."""

    def __init__(
        self,
        writer: ManagedSkillWriter,
        *,
        min_first_score: float = DEFAULT_MIN_FIRST_SCORE,
    ) -> None:
        """Create the gate.

        Args:
            writer: The managed-skill writer holding the candidates.
            min_first_score: The score a skill with no accepted version must
                reach, in ``(0, 1]``.

        Raises:
            ValueError: ``min_first_score`` is not in ``(0, 1]``.
        """
        if not 0.0 < min_first_score <= 1.0:
            raise ValueError("min_first_score must be in (0, 1]")
        self._writer = writer
        self._min_first_score = min_first_score

    async def review(
        self,
        skill_name: str,
        validate: ValidateFn,
        *,
        publish: bool = True,
    ) -> GateDecision:
        """Judge the candidate ``skill_name``: the staged one, else the live one.

        Accept iff the candidate exists, the validator succeeds, the score is
        a finite number, it reaches ``min_first_score`` when no earlier version
        was accepted, and it strictly beats the recorded best otherwise. Any
        other outcome rejects: a staged candidate is deleted, a live one rolled
        back (or removed, when it was a first version).

        Args:
            skill_name: Managed skill to review.
            validate: Async validator returning a score in ``[0, 1]``. While
                it runs, a staged candidate is readable at
                ``writer.staged_path(skill_name)`` and is in no catalog.
            publish: For a staged candidate that is accepted, move it into the
                catalog now. Pass ``False`` to decide first (a person has to
                approve) and call :meth:`publish` afterwards; a candidate that
                is not published is the caller's to discard (``writer.discard``).

        Returns:
            The :class:`GateDecision` taken.
        """
        staged = await self._writer.has_staged(skill_name)
        meta = await self._writer.read_meta(skill_name)
        best = meta["best_score"]
        version = meta["version"]

        if not staged and version < 1:
            logger.warning("Gate review of nonexistent skill '%s'", skill_name)
            return GateDecision(
                skill_name=skill_name, accepted=False, score=0.0, previous_best=best
            )

        fitness: FitnessVector | None = None
        try:
            raw = await validate(skill_name)
            if isinstance(raw, FitnessVector):
                fitness = raw
                score = raw.scalarize()
            else:
                score = float(raw)
        except Exception as exc:
            logger.warning(
                "Validator failed for skill '%s', rejecting (fail closed): %s",
                skill_name,
                exc,
            )
            return await self._reject(
                skill_name,
                staged=staged,
                score=0.0,
                best=best,
                details={"reason": f"validator failed: {exc}", "version": version},
            )

        details: dict[str, object] = {
            "score": score,
            "previous_best": best,
            "version": version,
            "staged": staged,
        }
        if fitness is not None:
            details["fitness"] = {
                "quality": fitness.quality,
                "latency_s": fitness.latency_s,
                "cost_usd": fitness.cost_usd,
            }

        reason = self._refusal(score, best)
        if reason is not None:
            logger.info(
                "Skill '%s' rejected (%s; score %s, best %s)",
                skill_name,
                reason,
                score,
                best,
            )
            return await self._reject(
                skill_name,
                staged=staged,
                score=score,
                best=best,
                details={**details, "reason": reason},
            )

        decision = GateDecision(
            skill_name=skill_name,
            accepted=True,
            score=score,
            previous_best=best,
            staged=staged,
        )
        if not staged:  # already live: the score is the record of its acceptance
            await self._writer.update_best_score(skill_name, score)
            await _audit_gate("self_modify.apply", skill_name, details, success=True)
            return decision
        if not publish:
            return decision
        return await self.publish(decision)

    async def publish(self, decision: GateDecision) -> GateDecision:
        """Move an accepted, staged candidate into the catalog.

        Anything that goes wrong (the skill changed since it was staged, the
        file no longer matches its pinned digest, the move failed) makes the
        decision a rejection and deletes the candidate.

        Args:
            decision: What :meth:`review` returned for the candidate.

        Returns:
            The decision, accepted when the candidate is now in the catalog.
        """
        if not decision.accepted or not decision.staged:
            return decision
        name = decision.skill_name
        details: dict[str, object] = {
            "score": decision.score,
            "previous_best": decision.previous_best,
        }
        try:
            await self._writer.publish(name, score=decision.score)
        except (ValueError, OSError) as exc:
            logger.warning("Skill '%s' could not be published: %s", name, exc)
            return await self._reject(
                name,
                staged=True,
                score=decision.score,
                best=decision.previous_best,
                details={**details, "reason": f"publish failed: {exc}"},
            )
        await _audit_gate("self_modify.apply", name, details, success=True)
        return decision

    def _refusal(self, score: float, best: float | None) -> str | None:
        """Why ``score`` does not stand, or ``None`` when it does."""
        if not math.isfinite(score):
            return "the score is not a finite number"
        if best is None:
            if score < self._min_first_score:
                return (
                    f"a first version must score at least {self._min_first_score:.2f}"
                )
            return None
        if score <= best:
            return "the score does not beat the best so far"
        return None

    async def _reject(
        self,
        skill_name: str,
        *,
        staged: bool,
        score: float,
        best: float | None,
        details: dict[str, object],
    ) -> GateDecision:
        # A staged candidate is deleted and nothing else: the live skill, if there
        # is one, is what earlier cycles proved and is not to be rolled back.
        gone = await (
            self._writer.discard(skill_name)
            if staged
            else self._writer.withdraw(skill_name)
        )
        await _audit_gate(
            "self_modify.reject",
            skill_name,
            {**details, "previous_best": best, "rolled_back": gone},
            success=False,
        )
        return GateDecision(
            skill_name=skill_name,
            accepted=False,
            score=score,
            previous_best=best,
            rolled_back=gone,
            staged=staged,
        )
