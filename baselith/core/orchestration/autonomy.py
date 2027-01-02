"""
Autonomy spectrum for the orchestrator.

Three-tier spectrum: SUPERVISED → SEMI_AUTONOMOUS → FULLY_AUTONOMOUS.
Each level dictates which tool categories require human approval. Upgrade
is gated by evaluation pass rate.

Integration hook: ``Orchestrator`` consults ``AutonomyPolicy.requires_approval``
before invoking any mutating tool. ``AutonomyUpgradeGate`` is consulted by
operators (CLI / admin endpoint) to advance the level.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Final


class AutonomyLevel(IntEnum):
    """Discrete autonomy levels, ordered by trust."""

    SUPERVISED = 0
    SEMI_AUTONOMOUS = 1
    FULLY_AUTONOMOUS = 2


class ToolCategory(str):
    """Coarse-grained tool categories used by the approval matrix."""


READ_ONLY: Final[str] = "read_only"
MUTATING: Final[str] = "mutating"
DESTRUCTIVE: Final[str] = "destructive"
EXTERNAL_SIDE_EFFECT: Final[str] = "external_side_effect"
#: Changes to the system's own future behavior (skill synthesis, prompt
#: tuning): reviewed like any high-stakes action below full autonomy.
SELF_MODIFY: Final[str] = "self_modify"

ALL_CATEGORIES: Final[frozenset[str]] = frozenset(
    {READ_ONLY, MUTATING, DESTRUCTIVE, EXTERNAL_SIDE_EFFECT, SELF_MODIFY}
)


_APPROVAL_MATRIX: Final[dict[AutonomyLevel, frozenset[str]]] = {
    AutonomyLevel.SUPERVISED: frozenset(
        {MUTATING, DESTRUCTIVE, EXTERNAL_SIDE_EFFECT, SELF_MODIFY}
    ),
    AutonomyLevel.SEMI_AUTONOMOUS: frozenset(
        {DESTRUCTIVE, EXTERNAL_SIDE_EFFECT, SELF_MODIFY}
    ),
    AutonomyLevel.FULLY_AUTONOMOUS: frozenset(),
}


_UPGRADE_THRESHOLDS: Final[dict[AutonomyLevel, float]] = {
    AutonomyLevel.SEMI_AUTONOMOUS: 0.90,
    AutonomyLevel.FULLY_AUTONOMOUS: 0.98,
}


@dataclass(frozen=True)
class AutonomyPolicy:
    """Runtime policy: which tool categories need approval at this level."""

    level: AutonomyLevel = AutonomyLevel.SUPERVISED
    require_audit_log: bool = True

    def requires_approval(self, category: str) -> bool:
        """Return True if a tool of the given category needs human approval."""
        if category not in ALL_CATEGORIES:
            raise ValueError(
                f"Unknown tool category '{category}'. "
                f"Expected one of {sorted(ALL_CATEGORIES)}"
            )
        return category in _APPROVAL_MATRIX[self.level]

    def narrow(self, other: AutonomyPolicy) -> AutonomyPolicy:
        """The stricter of the two: the lower level asks for more approvals."""
        return self if self.level <= other.level else other


#: Longest approval reason shown to a reviewer (characters).
MAX_APPROVAL_REASON_CHARS: Final[int] = 500


class ApprovalRequiredError(PermissionError):
    """Raised when a tool needs human approval and none was granted.

    Carries enough context for callers to surface a meaningful denial to
    the agent loop (which tool, which category, why it was blocked).
    """

    def __init__(self, tool_name: str, category: str, reason: str) -> None:
        self.tool_name = tool_name
        self.category = category
        self.reason = reason
        super().__init__(
            f"Tool '{tool_name}' (category={category}) requires human "
            f"approval: {reason}"
        )


class ApprovalPendingError(ApprovalRequiredError):
    """Raised when a run has been durably paused pending human approval.

    Unlike a plain :class:`ApprovalRequiredError` (a terminal denial), this
    signals that the run's checkpoint is in the ``awaiting_approval`` state:
    record a decision with
    :func:`baselith.core.orchestration.checkpoint.record_approval_decision`, then
    resume with ``process(run_id=..., resume=True)``.
    """

    def __init__(self, tool_name: str, category: str, run_id: str) -> None:
        self.run_id = run_id
        super().__init__(
            tool_name,
            category,
            f"run '{run_id}' paused awaiting approval — record a decision and resume",
        )


def _accepts_keyword(fn: Any, name: str) -> bool:
    """Whether ``fn`` takes ``name`` — a duck-typed checkpoint may predate it."""
    import inspect

    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


#: Longest identifier shown to a reviewer: one is an identifier, not a paragraph.
MAX_REQUESTER_CHARS = 64


def _describe(who: dict[str, str]) -> str:
    """``who`` as one short phrase for a reviewer.

    Each identifier is one bounded line, so a subject or a client id from an
    external identity provider cannot push the arguments out of view or fake a
    second line of what the reviewer reads. The agent is the in-process name the
    code declared, not an authenticated identity, and is labelled so.
    """
    from baselith.core.orchestration.hook_redaction import single_line

    def shown(key: str) -> str:
        # Quoted, so an identifier cannot read as another field of the phrase.
        return json.dumps(single_line(who[key], MAX_REQUESTER_CHARS))

    parts = []
    if "user_id" in who:
        parts.append(f"for user {shown('user_id')}")
    if "client_id" in who:
        parts.append(f"through client {shown('client_id')}")
    if "agent_id" in who:
        parts.append(f"by agent {shown('agent_id')} (declared)")
    return " ".join(parts)


async def enforce_approval(
    policy: AutonomyPolicy,
    category: str,
    tool_name: str,
    human_intervention: Any | None = None,
    *,
    timeout: int | None = None,
    checkpoint: Any | None = None,
    args_digest: str | None = None,
    args_preview: str | Callable[[], str | None] | None = None,
    force: bool = False,
    reason: str | None = None,
) -> None:
    """Gate a tool invocation behind the autonomy approval matrix.

    Fail-closed semantics: when the policy requires approval for the tool's
    category and no approval channel is available (or the human denies), the
    call raises instead of silently proceeding.

    With a ``checkpoint`` (:class:`~baselith.core.orchestration.checkpoint.CheckpointManager`)
    the gate becomes **durable**: a reviewer decision already recorded on the
    checkpoint is consumed first (resume path), and when approval is needed
    but no synchronous channel exists, the run is persisted
    ``awaiting_approval`` and :class:`ApprovalPendingError` is raised instead
    of a terminal denial.

    Args:
        policy: Active autonomy policy.
        category: Tool category (one of ``ALL_CATEGORIES``).
        tool_name: Name of the tool being invoked (for audit/error context).
        human_intervention: Optional ``baselith.core.human.HumanIntervention``-like
            object exposing ``request_approval(description, timeout, context)``.
        timeout: Optional approval wait timeout in seconds.
        checkpoint: Optional checkpoint manager enabling durable
            pause/resume around the approval.
        args_digest: Optional SHA-256 of the call's canonicalised arguments.
            With a ``checkpoint`` it binds the durable request and the
            recorded decision to this one call, so an approval for one set of
            arguments never covers another. Without it, a decision matches by
            tool and category as before.
        args_preview: Redacted, bounded text of the arguments the reviewer is
            shown (the digest alone is unreadable): on the durable request,
            and as ``context["args_preview"]`` of a synchronous one (a longer
            text is cut, head and tail kept and the cut announced). It is
            what :func:`~baselith.core.orchestration.approval_preview.args_preview`
            builds, with ``args_digest`` as ``context["args_digest"]``. May be
            a zero-argument callable returning that text: it is called only
            once the matrix (or ``force``) asks for a person, so a call that
            needs no approval never pays for a preview.
        force: Ask for approval even when the matrix would not (a tool hook
            required it). The rest of the gate is unchanged: a recorded
            decision is consumed, a missing channel pauses or refuses.
        reason: Why approval is needed, shown to the reviewer: in the
            synchronous request's description and context, and prefixed to
            the durable request's preview.

    Raises:
        ApprovalPendingError: Run durably paused awaiting an async decision.
        ApprovalRequiredError: Approval needed but unavailable or denied.
        ValueError: Unknown category (propagated from the policy).
    """
    if not force and not policy.requires_approval(category):
        return

    if callable(args_preview):
        args_preview = args_preview()

    from baselith.core.orchestration.approval_preview import (
        MAX_PREVIEW_CHARS,
        compose_preview,
        cut_with_marker,
    )

    # The arguments as the reviewer will read them, before a reason or a
    # requester is put in front: what a synchronous channel is shown, and what
    # the stored preview is built around. A caller's own text is bounded here,
    # and its cut announced, like the preview this module's callers build.
    arguments = (
        cut_with_marker(args_preview, MAX_PREVIEW_CHARS)
        if args_preview is not None
        else None
    )

    if reason:
        # Whoever passed it, the reason is one bounded line, and the combined
        # preview is built so that neither it nor the requester can push the
        # arguments out of view or fake a second line of what the reviewer reads.
        from baselith.core.orchestration.hook_redaction import single_line

        reason = single_line(reason, MAX_APPROVAL_REASON_CHARS) or None

    # Who asks, for the human who is asked: an approval that names only a tool
    # reads the same whether a person's own agent or a third party's agent
    # acting for them is behind it. Empty (and invisible) where nobody is bound.
    from baselith.core.orchestration.hook_identity import requester

    who = requester()
    shown_who = f"[{_describe(who)}]" if who else ""
    if reason or shown_who:
        # The lead gives way before the arguments do, and a cut is announced.
        args_preview = compose_preview(shown_who, reason or "", arguments)
    else:
        args_preview = arguments

    # Passed positionally and only when known, so a duck-typed checkpoint that
    # predates the digest keeps working for callers that supply none.
    bound = () if args_digest is None else (args_digest,)
    if checkpoint is not None:
        decision = checkpoint.approval_decision(tool_name, category, *bound)
        if decision is True:
            return
        if decision is False:
            raise ApprovalRequiredError(
                tool_name, category, "denied by recorded reviewer decision"
            )

    if human_intervention is None:
        if checkpoint is not None:
            shown = (
                {"preview": args_preview}
                if args_preview is not None
                and _accepts_keyword(checkpoint.await_approval, "preview")
                else {}
            )
            await checkpoint.await_approval(tool_name, category, *bound, **shown)
            raise ApprovalPendingError(tool_name, category, checkpoint.run_id)
        raise ApprovalRequiredError(
            tool_name,
            category,
            "no human-approval channel is available on this transport",
        )
    description = (
        f"Tool '{tool_name}' (category={category}) requires approval at "
        f"autonomy level {policy.level.name}."
    )
    request_context: dict[str, Any] = {"tool": tool_name, "category": category}
    if who:
        request_context["requested_by"] = who
        description = f"{description} Requested by {_describe(who)}."
    if reason:
        description = f"{description} Reason: {reason}"
        request_context["reason"] = reason
    # What the person is asked to approve: the arguments as the call will run
    # with them (redacted, bounded) and the digest a durable decision binds to.
    if arguments:
        request_context["args_preview"] = arguments
    if args_digest is not None:
        request_context["args_digest"] = args_digest
    approved = await human_intervention.request_approval(
        description,
        timeout=timeout,
        context=request_context,
    )
    if not approved:
        raise ApprovalRequiredError(tool_name, category, "denied by human reviewer")


@dataclass
class AutonomyUpgradeGate:
    """Decides whether an upgrade to a higher level is permitted."""

    red_team_pass_rate: float = 1.0
    eval_pass_rate: float = 0.0
    successful_runs: int = 0
    minimum_runs: int = 50
    blockers: list[str] = field(default_factory=list)

    def can_upgrade_to(self, target: AutonomyLevel) -> tuple[bool, list[str]]:
        """Return ``(allowed, reasons_blocked)`` for a proposed upgrade."""
        reasons: list[str] = list(self.blockers)
        threshold = _UPGRADE_THRESHOLDS.get(target)
        if threshold is None:
            reasons.append(f"no upgrade path defined for {target.name}")
            return False, reasons
        if self.eval_pass_rate < threshold:
            reasons.append(
                f"eval_pass_rate={self.eval_pass_rate:.2f} < {threshold:.2f}"
            )
        if self.red_team_pass_rate < 1.0:
            reasons.append(f"red_team_pass_rate={self.red_team_pass_rate:.2f} < 1.00")
        if self.successful_runs < self.minimum_runs:
            reasons.append(
                f"successful_runs={self.successful_runs} < {self.minimum_runs}"
            )
        return (len(reasons) == 0), reasons
