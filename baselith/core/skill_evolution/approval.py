"""Who decides that an eval-accepted skill joins the shared catalog.

By default a person does, for a new skill and for a revision of one that
already stands: the text was written by a model from observed failures, and
every tenant reads it. The two differ in what happens when nobody can be asked.
A new skill is dropped, as nothing depends on it yet. A revision stays staged
and pending, the live skill untouched, until
:meth:`SkillApprovalMixin.decide_pending` settles it or the pending ceiling
clears it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger
from baselith.core.skill_evolution.types import GateDecision, PatternStatus

if TYPE_CHECKING:
    from baselith.core.skill_evolution.gating import SkillGate
    from baselith.core.skill_evolution.proposer import SkillProposer
    from baselith.core.skill_evolution.store import PatternStore
    from baselith.core.skill_evolution.writer import ManagedSkillWriter

__all__ = ["SkillApprovalMixin"]

logger = get_logger(__name__)

#: Characters of a staged skill shown to the person asked to approve it.
_PREVIEW_CHARS = 4_000


def _preview(text: str) -> str:
    """The head of a staged skill for an approval request, with the cut said."""
    if len(text) <= _PREVIEW_CHARS:
        return text
    return (
        f"{text[:_PREVIEW_CHARS]}\n[... {len(text) - _PREVIEW_CHARS} more characters]"
    )


class SkillApprovalMixin:
    """The human-approval step of ``SkillEvolutionService``."""

    if TYPE_CHECKING:
        store: PatternStore
        writer: ManagedSkillWriter
        proposer: SkillProposer | None
        gate: SkillGate | None

    async def decide_pending(
        self, skill_name: str, *, approved: bool, digest: str
    ) -> GateDecision:
        """Settle a candidate left pending by :meth:`evolve`.

        ``writer.list_pending_approvals()`` names what is waiting and
        ``writer.read_staged(name)`` is the text to review. Call this under the
        tenant the evolution cycle ran under: its patterns are stored there.

        Args:
            skill_name: The pending candidate.
            approved: Publish it, or delete it.
            digest: The ``sha256`` of the text that was reviewed. Another
                candidate staged since then is not what was approved.

        Returns:
            The final decision. An approved candidate that cannot be published
            (the live skill changed meanwhile) is rejected and deleted.

        Raises:
            ValueError: Nothing is pending under that name, or the digest is
                not that of the pending candidate.
        """
        request = await self.writer.pending_approval(skill_name)
        if request is None or request["score"] is None or self.gate is None:
            raise ValueError(f"no skill named {skill_name!r} is waiting for approval")
        if digest != request["sha256"]:
            raise ValueError(
                f"the pending candidate of skill {skill_name!r} is not the text "
                "that was reviewed"
            )
        meta = await self.writer.read_meta(skill_name)
        decision = GateDecision(
            skill_name=skill_name,
            accepted=True,
            score=float(request["score"]),
            previous_best=meta["best_score"],
            staged=True,
        )
        if approved:
            decision = await self.gate.publish(decision)
        else:
            decision = await self._deny(decision, "denied by human reviewer")
        await self._settle_patterns(decision, request["source_pattern_ids"])
        return decision

    async def _settle_patterns(
        self, decision: GateDecision, pattern_ids: list[str]
    ) -> None:
        """Promote the patterns of a published skill; rest the others'."""
        if decision.accepted:
            for pattern_id in pattern_ids:
                await self.store.set_status(pattern_id, PatternStatus.PROMOTED)
        elif self.proposer is not None:
            self.proposer.record_rejection(pattern_ids)

    async def _revision_pending(self, skill_name: str) -> bool:
        """Whether a revision of *skill_name* is waiting for a person."""
        request = await self.writer.pending_approval(skill_name)
        return request is not None and request["mode"] == "revise"

    async def _require_human_approval(
        self,
        skill_name: str,
        decision: GateDecision,
        policy: Any,
        human: Any | None,
        source_pattern_ids: list[str],
    ) -> GateDecision:
        """Hold an eval-accepted candidate for human review (fail closed).

        The request carries the SHA-256 of the staged text and a bounded
        preview of it, so what a person approves is what is published. The
        candidate is marked as waiting while the person decides, so the next
        cycle's stale purge does not delete it from under them. Only a person's
        "no" deletes a revision: when nobody could be asked, it stays pending.
        """
        from baselith.core.orchestration.autonomy import (
            SELF_MODIFY,
            ApprovalRequiredError,
            enforce_approval,
        )

        if not policy.requires_approval(SELF_MODIFY):
            return decision
        text = await self.writer.read_staged(skill_name)
        digest = await self.writer.staged_digest(skill_name)
        preview = None if text is None else _preview(text)
        await self.writer.mark_approval_pending(
            skill_name, score=decision.score, source_pattern_ids=source_pattern_ids
        )
        try:
            await enforce_approval(
                policy,
                SELF_MODIFY,
                skill_name,
                human,
                args_digest=digest,
                args_preview=preview,
                reason="a generated skill is about to join the shared skill catalog",
            )
        except Exception as exc:
            denied = human is not None and isinstance(exc, ApprovalRequiredError)
            if not denied and await self._revision_pending(skill_name):
                logger.warning(
                    "The revision of skill '%s' passed the eval gate and waits for "
                    "approval (%s); the live version stays.",
                    skill_name,
                    exc,
                )
                return decision.model_copy(update={"accepted": False, "pending": True})
            return await self._deny(decision, str(exc))
        await self.writer.clear_approval_pending(skill_name)
        return decision

    async def _deny(self, decision: GateDecision, reason: str) -> GateDecision:
        """Delete a candidate that was refused, and put the refusal on record."""
        skill_name = decision.skill_name
        logger.warning(
            "Skill '%s' passed the eval gate but was not approved for "
            "self-modification (%s); deleting the candidate.",
            skill_name,
            reason,
        )
        rolled_back = await self.writer.discard(skill_name)
        try:
            from baselith.core.observability.audit import (
                AuditEventType,
                get_audit_logger,
            )

            await get_audit_logger().log(
                AuditEventType.SELF_MODIFY_ROLLBACK,
                resource=skill_name,
                action="skill_evolution.approval_rollback",
                details={"reason": reason, "rolled_back": rolled_back},
                success=False,
            )
        except Exception:  # pragma: no cover - observability only
            logger.debug("skill_rollback_audit_failed", exc_info=True)
        return decision.model_copy(
            update={"accepted": False, "rolled_back": rolled_back}
        )
