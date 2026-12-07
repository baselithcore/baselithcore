"""Outcome-fed routing scoreboard.

A static routing table encodes what someone believed at design time. The
production traffic knows better: if a cheap model clears 99% of the log
parsing, there is no reason to keep paying flagship prices for it, and if a
model silently degrades on a category, the table is the last place anyone
looks.

This module turns the table into a scoreboard that updates itself from
recorded outcomes, with the two guards that keep it from being worse than
the static default:

* a **minimum-sample guard** — one lucky run cannot get an architecture
  review downgraded;
* a **margin** — a challenger must beat the incumbent by a real gap, not by
  measurement noise, before the routing changes.

The scoreboard never picks a model on its own: it can only prefer one of the
candidates the policy already considers legitimate for that category.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Final

from baselith.core.models.routing import (
    Complexity,
    ModelRouter,
    RoutingDecision,
    RoutingPolicy,
    TaskCategory,
    cost_per_1k_usd,
)
from baselith.core.observability.audit import AuditEventType
from baselith.core.observability.logging import get_logger
from baselith.core.observability.self_modify import audit_self_modification

logger = get_logger(__name__)

#: How many routing situations a router remembers the effective model of. A
#: situation is a (category, static pick, cost guard) triple; the bound only
#: matters for a caller that varies the cost guard continuously.
_MAX_REMEMBERED_DECISIONS: Final = 512
_AUDIT_ACTOR: Final = "system:routing_scoreboard"

_DecisionKey = tuple[TaskCategory, str, float | None]

__all__ = ["LearnedModelRouter", "RouteStats", "RoutingScoreboard"]


@dataclass
class RouteStats:
    """Recorded outcomes for one ``(category, model)`` pair."""

    attempts: int = 0
    successes: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0

    @property
    def success_rate(self) -> float:
        """Fraction of successful attempts (0.0 when never attempted)."""
        return self.successes / self.attempts if self.attempts else 0.0

    @property
    def avg_cost_usd(self) -> float:
        """Mean cost per attempt."""
        return self.cost_usd / self.attempts if self.attempts else 0.0

    @property
    def avg_latency_ms(self) -> float:
        """Mean latency per attempt."""
        return self.latency_ms / self.attempts if self.attempts else 0.0


@dataclass
class RoutingScoreboard:
    """Per-``(category, model)`` success tracking with confidence guards.

    Args:
        min_samples: Attempts a pair needs before it is allowed to influence
            routing at all.
        margin: How much better a challenger's success rate must be than the
            incumbent's to justify overriding the static policy.

    The scoreboard is thread-safe: recording happens on request paths that
    may run concurrently.
    """

    min_samples: int = 20
    margin: float = 0.05
    _stats: dict[tuple[TaskCategory, str], RouteStats] = field(
        default_factory=dict, init=False, repr=False
    )
    _lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )

    def __post_init__(self) -> None:
        if self.min_samples < 1:
            raise ValueError("min_samples must be >= 1")
        if not 0.0 <= self.margin <= 1.0:
            raise ValueError("margin must be within [0.0, 1.0]")

    def record(
        self,
        category: TaskCategory,
        model_id: str,
        *,
        success: bool,
        cost_usd: float = 0.0,
        latency_ms: int = 0,
    ) -> None:
        """Record one observed outcome.

        Args:
            category: Task bucket the call belonged to.
            model_id: Model that served the call.
            success: Whether the call met its acceptance criterion. Define
                that criterion outside this module — the scoreboard trusts
                what it is told, so a lenient verifier produces a lenient
                routing table.
            cost_usd: Observed cost, for reporting.
            latency_ms: Observed latency, for reporting.
        """
        key = (category, model_id)
        with self._lock:
            stats = self._stats.setdefault(key, RouteStats())
            stats.attempts += 1
            stats.successes += int(success)
            stats.cost_usd += max(0.0, cost_usd)
            stats.latency_ms += max(0, latency_ms)

    def stats_for(self, category: TaskCategory, model_id: str) -> RouteStats | None:
        """Return the recorded stats for a pair, or None if never recorded."""
        with self._lock:
            stats = self._stats.get((category, model_id))
            return RouteStats(**vars(stats)) if stats is not None else None

    def candidates(self, category: TaskCategory) -> dict[str, RouteStats]:
        """Return every model recorded for *category*, copied."""
        with self._lock:
            return {
                model: RouteStats(**vars(stats))
                for (cat, model), stats in self._stats.items()
                if cat == category
            }

    def prefer(
        self,
        category: TaskCategory,
        incumbent: str,
        allowed: set[str] | None = None,
    ) -> str | None:
        """Suggest a better model than *incumbent* for *category*.

        Args:
            category: Task bucket being routed.
            incumbent: Model the static policy chose.
            allowed: Optional restriction to models the deployment permits.
                Anything outside it is ignored, so the scoreboard can never
                route to a model the policy would not have considered.

        Returns:
            The challenger's model id, or None when no candidate has enough
            samples or a wide enough margin. Returning None is the common
            case by design — the static policy stays in charge until the
            evidence is unambiguous.
        """
        pool = self.candidates(category)
        incumbent_stats = pool.get(incumbent)
        # An incumbent with too few samples is not a baseline worth beating.
        incumbent_rate = (
            incumbent_stats.success_rate
            if incumbent_stats and incumbent_stats.attempts >= self.min_samples
            else None
        )

        best: tuple[str, float] | None = None
        for model, stats in pool.items():
            if model == incumbent or stats.attempts < self.min_samples:
                continue
            if allowed is not None and model not in allowed:
                continue
            if (
                incumbent_rate is not None
                and stats.success_rate < incumbent_rate + self.margin
            ):
                continue
            if incumbent_rate is None and stats.success_rate < 1.0 - self.margin:
                # No trustworthy baseline: only a near-perfect challenger may
                # move traffic, and even then it must clear min_samples.
                continue
            if best is None or stats.success_rate > best[1]:
                best = (model, stats.success_rate)

        return best[0] if best else None

    def snapshot(self) -> dict[str, dict[str, float | int]]:
        """Export the scoreboard for logging or a dashboard."""
        with self._lock:
            return {
                f"{category.value}:{model}": {
                    "attempts": stats.attempts,
                    "successes": stats.successes,
                    "success_rate": round(stats.success_rate, 4),
                    "avg_cost_usd": round(stats.avg_cost_usd, 6),
                    "avg_latency_ms": round(stats.avg_latency_ms, 2),
                }
                for (category, model), stats in self._stats.items()
            }


def _stats_summary(stats: RouteStats | None) -> dict[str, float | int] | None:
    """The evidence behind a model in an audit record (``None`` if unrecorded)."""
    if stats is None:
        return None
    return {
        "attempts": stats.attempts,
        "success_rate": round(stats.success_rate, 4),
    }


class LearnedModelRouter(ModelRouter):
    """A :class:`ModelRouter` whose picks a scoreboard may override.

    The static policy always decides first; the scoreboard only gets to
    substitute a model that (a) the policy already lists for some category,
    (b) has cleared ``min_samples``, and (c) beats the incumbent by the
    configured margin. Every override is reported through
    ``RoutingDecision.rule == "learned_override"``, so an audit can tell a
    policy decision from a learned one.

    A change of that decision is recorded on the audit trail as a
    ``self_modify.*`` event with the model before and after, the evidence and
    the actor: a new override and a switch to another challenger are
    ``self_modify.apply``, the scoreboard handing a category back to the static
    policy is ``self_modify.rollback``. A call that repeats the decision in
    force records nothing, and neither does recording a sample.

    Args:
        policy: Static routing policy.
        scoreboard: Outcome scoreboard. Passing None makes this class behave
            exactly like :class:`ModelRouter`.
    """

    def __init__(
        self,
        policy: RoutingPolicy | None = None,
        scoreboard: RoutingScoreboard | None = None,
    ) -> None:
        super().__init__(policy)
        self._scoreboard = scoreboard
        # What this router last decided per situation, to tell a change of
        # decision from a repeat of it. Process-local by design: each worker
        # holds its own scoreboard and audits its own decisions.
        self._effective: OrderedDict[_DecisionKey, str] = OrderedDict()
        self._effective_lock = threading.Lock()

    @property
    def scoreboard(self) -> RoutingScoreboard | None:
        """The attached scoreboard, if any."""
        return self._scoreboard

    def _allowed_models(self, max_cost_per_1k_usd: float | None = None) -> set[str]:
        """Every model the static policy can produce, within the cost guard.

        Args:
            max_cost_per_1k_usd: When given, models whose approximate cost per
                1K tokens exceeds it are excluded — the scoreboard must not be
                able to substitute a model the static policy was just forbidden
                from choosing.

        Returns:
            The candidate set the scoreboard may choose from.
        """
        allowed = set(self.policy.primary.values())
        for upgrades in self.policy.complexity_upgrade.values():
            allowed.update(upgrades.values())
        if max_cost_per_1k_usd is None:
            return allowed
        return {
            model for model in allowed if cost_per_1k_usd(model) <= max_cost_per_1k_usd
        }

    def select(
        self,
        category: TaskCategory,
        complexity: Complexity = Complexity.MEDIUM,
        *,
        max_cost_per_1k_usd: float | None = None,
    ) -> RoutingDecision:
        """Route the task, letting the scoreboard override when confident.

        ``max_cost_per_1k_usd`` is applied first, by the static policy (see
        :meth:`baselith.core.models.routing.RoutingPolicy.select`) — *and then again* to
        the scoreboard's candidate set. The second application is the point:
        the candidate set is every model the policy can produce for **any**
        category, so without it the scoreboard could answer a budgeted request
        with a flagship the static layer had just refused, silently undoing the
        one guard the caller asked for. When nothing in the scoreboard's reach
        fits the budget, the static (cost-guarded) decision stands.
        """
        decision = super().select(
            category, complexity, max_cost_per_1k_usd=max_cost_per_1k_usd
        )
        if self._scoreboard is None:
            return decision

        challenger = self._scoreboard.prefer(
            category,
            decision.model_id,
            allowed=self._allowed_models(max_cost_per_1k_usd),
        )
        self._audit_if_changed(
            category,
            complexity,
            decision.model_id,
            challenger,
            max_cost_per_1k_usd,
            self._scoreboard,
        )
        if challenger is None:
            return decision

        logger.info(
            "Learned routing override for %s: %s -> %s",
            category.value,
            decision.model_id,
            challenger,
        )
        return RoutingDecision(
            model_id=challenger,
            rule="learned_override",
            category=category,
            complexity=complexity,
        )

    def _remember(self, key: _DecisionKey, effective: str) -> str | None:
        """Store the effective model for ``key``; return the previous one."""
        with self._effective_lock:
            previous = self._effective.get(key)
            self._effective[key] = effective
            self._effective.move_to_end(key)
            while len(self._effective) > _MAX_REMEMBERED_DECISIONS:
                self._effective.popitem(last=False)
        return previous

    def _audit_if_changed(
        self,
        category: TaskCategory,
        complexity: Complexity,
        incumbent: str,
        challenger: str | None,
        max_cost_per_1k_usd: float | None,
        scoreboard: RoutingScoreboard,
    ) -> None:
        """Record the decision on the audit trail when it differs from the last.

        Never raises and never alters the decision: the caller has already
        chosen, and the record is written afterwards.
        """
        try:
            effective = challenger or incumbent
            key: _DecisionKey = (category, incumbent, max_cost_per_1k_usd)
            previous = self._remember(key, effective)
            # No history means the static pick was in force.
            before = previous if previous is not None else incumbent
            if effective == before:
                return
            reverted = effective == incumbent
            audit_self_modification(
                AuditEventType.SELF_MODIFY_ROLLBACK
                if reverted
                else AuditEventType.SELF_MODIFY_APPLY,
                resource=f"routing:{category.value}",
                action="routing.override_revert" if reverted else "routing.override",
                before=before,
                after=effective,
                reason=(
                    "the challenger no longer clears the margin over the static "
                    "pick; the static policy decides again"
                    if reverted
                    else "the challenger cleared the sample floor and beat the "
                    "incumbent by the configured margin"
                ),
                actor=_AUDIT_ACTOR,
                details={
                    "category": category.value,
                    "complexity": complexity.value,
                    "incumbent": incumbent,
                    "max_cost_per_1k_usd": max_cost_per_1k_usd,
                    "margin": scoreboard.margin,
                    "min_samples": scoreboard.min_samples,
                    "incumbent_stats": _stats_summary(
                        scoreboard.stats_for(category, incumbent)
                    ),
                    "challenger_stats": _stats_summary(
                        scoreboard.stats_for(category, challenger or before)
                    ),
                },
            )
        except Exception:  # silent-ok: audit never changes a decision
            logger.debug("routing_override_audit_failed", exc_info=True)
