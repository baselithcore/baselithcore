"""Contrastive refinement of an agent's configuration on one task.

:class:`~baselith.core.optimization.evolution.EvolutionEngine` needs a scorer,
and :func:`~baselith.core.optimization.compile.compile_prompt` needs eval
cases. Most work an agent meets has neither: it is a task nobody wrote a
grader for. This module improves the configuration anyway, from the one signal
that is always available — *what the agent did* — in three moves:

1. **Two proposals.** From runs of the unchanged bundle, two authors each propose
   edits through one lens: how the agent works, and what a practitioner of the
   field knows. Keeping the lenses apart stops one proposal from being a vague
   average of both.
2. **A run each.** Each proposed bundle runs the *same task* once. The contrast
   between runs is the evidence: an edit is judged by what changed in the run,
   not by how sensible it reads.
3. **A merge.** A composer merges what the runs support, component by
   component, and the composed bundles run too.

The delivered result is then chosen blind among the composed runs and, by
default, the unchanged ones — so keeping the original configuration stays a
live outcome at every step, and a refinement never has to ship a change to
justify itself. A composed bundle whose result is the very text an unchanged
run delivered is not adopted either: it showed no benefit here. Afterwards a
reflector records what each edit did and at most one evidence-backed lesson,
which later refinements read as a hypothesis.

``k`` is the budget. ``parallel`` spends it on width (``k``
independent proposals per lens, then ``k`` independent composers);
``sequential`` on depth (``k`` rounds, each editing the previous checkpoint
with the whole history in view). Either way the bounds are fixed by
construction: at most ``4k`` runs of the task and ``6k + 4`` model requests
(two per proposal and per composition, two for the selection, two for the
record). Nothing a model, a budget stop or the caller's own executor and check
can do makes :meth:`ContrastiveRefiner.refine` raise once it has started: a
stage that fails inherits its parent, a selection that fails keeps the
unchanged configuration, and the reason is on the report.

Nothing here applies a change. :meth:`ContrastiveRefiner.refine` returns the
bundle it would adopt; landing it is the caller's decision, and the proposal is
recorded on the self-modification audit trail.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping, Sequence
from typing import Any, Final, Literal

from baselith.core.evaluation.blind_selection import BlindChoice, select_blind
from baselith.core.observability.logging import get_logger
from baselith.core.optimization.refinement.reflection import (
    consistent_with_adoption,
    lesson_pattern,
    prior_lessons,
    reflect,
    supported_lesson,
)
from baselith.core.optimization.refinement.runs import (
    BundleKey,
    RunState,
    bundle_key,
    run_parallel,
    run_sequential,
)
from baselith.core.optimization.refinement.stages import Author
from baselith.core.optimization.refinement.surface import (
    ExtraCheck,
    bundle_problems,
    changed_components,
    overlap,
)
from baselith.core.optimization.refinement.types import (
    Bundle,
    EditVerdict,
    Executor,
    Lesson,
    Mode,
    Probe,
    RefinementReport,
    Stage,
    Surface,
)
from baselith.core.skill_evolution.store import PatternStore

logger = get_logger(__name__)

__all__ = ["MAX_K", "ContrastiveRefiner"]

#: Largest budget accepted: ``4k`` runs of the task is real money.
MAX_K: Final = 8


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


class ContrastiveRefiner:
    """Refine a bundle on one task from run contrasts, with no reference answer.

    Args:
        surface: Which components exist and which are always in context.
        executor: ``(bundle, task) -> Execution`` — runs the task once under a
            bundle. An executor that raises is recorded as a run that
            delivered nothing; it never aborts the refinement.
        llm_service: LLM override for the authors, the selector and the
            reflector; defaults to the shared service.
        model: Model override for those calls.
        task_category: Routing category for those calls.
        pattern_store: Where a supported lesson is stored, and where earlier
            lessons are read from. ``None`` keeps the lesson on the report only.
        min_lesson_observations: How many times a lesson must have been learned
            before a later refinement is shown it. ``1`` (default) shows a
            lesson learned once; raise it when the authors are small models
            whose single lessons are weak. A lesson promoted in the store is
            shown either way.
        extra_check: The caller's own invariants on a bundle
            (``bundle -> problems``), fed back to the author on a violation.
        select_from: ``mixed`` (default) lets the runs of the unchanged bundle
            compete in the blind selection, so "no change" can win; ``finals``
            chooses among the composed bundles only.
        max_concurrency: Runs and model requests in flight at once.
        max_evidence_chars: Characters shown of each run output, trajectory and
            component. Cutting too hard hides the moments an edit must cite.
    """

    def __init__(
        self,
        surface: Surface,
        executor: Executor,
        *,
        llm_service: Any | None = None,
        model: str | None = None,
        task_category: str | None = None,
        pattern_store: PatternStore | None = None,
        min_lesson_observations: int = 1,
        extra_check: ExtraCheck | None = None,
        select_from: Literal["mixed", "finals"] = "mixed",
        max_concurrency: int = 4,
        max_evidence_chars: int = 12_000,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        if max_evidence_chars < 1_000:
            raise ValueError("max_evidence_chars must be >= 1000")
        if min_lesson_observations < 1:
            raise ValueError("min_lesson_observations must be >= 1")
        if select_from not in ("mixed", "finals"):
            raise ValueError("select_from must be 'mixed' or 'finals'")
        self._surface = surface
        self._executor = executor
        self._llm_service = llm_service
        self._model = model
        self._task_category = task_category
        self._pattern_store = pattern_store
        self._min_lesson_observations = min_lesson_observations
        self._extra_check = extra_check
        self._select_from = select_from
        self._max_concurrency = max_concurrency
        self._max_evidence_chars = max_evidence_chars

    async def refine(
        self,
        task: str,
        base: Mapping[str, str],
        *,
        k: int = 1,
        mode: Mode = "parallel",
        source: str = "",
    ) -> RefinementReport:
        """Refine ``base`` on ``task`` and report what would be adopted.

        Args:
            task: The work, as the agent receives it.
            base: The bundle to start from.
            k: Budget, ``1`` .. :data:`MAX_K`.
            mode: ``parallel`` (width) or ``sequential`` (depth).
            source: The material the work is done from, when there is any; the
                blind selection checks results against it.

        Returns:
            The report. ``adopted`` equals ``base`` when no change earned its
            place — a valid outcome, not a failure.

        Raises:
            ValueError: On an empty task, a ``k`` out of range, an unknown
                mode, or a ``base`` that breaks the surface's own rules.
        """
        if not task.strip():
            raise ValueError("task must not be empty")
        if not 1 <= k <= MAX_K:
            raise ValueError(f"k must be between 1 and {MAX_K}")
        if mode not in ("parallel", "sequential"):
            raise ValueError("mode must be 'parallel' or 'sequential'")
        base_bundle = dict(base)
        problems = bundle_problems(
            self._surface, base_bundle, base_bundle, extra_check=self._extra_check
        )
        if problems:
            raise ValueError(
                "the base configuration breaks its own surface: " + " | ".join(problems)
            )

        author = Author(
            self._surface,
            llm_service=self._llm_service,
            model=self._model,
            task_category=self._task_category,
            extra_check=self._extra_check,
            origin=base_bundle,
            max_evidence_chars=self._max_evidence_chars,
        )
        run = RunState(
            task=task,
            base=base_bundle,
            k=k,
            executor=self._executor,
            gate=asyncio.Semaphore(self._max_concurrency),
        )
        base_probes = list(
            await asyncio.gather(
                *(run.execute(f"base{i}", base_bundle) for i in range(1, k + 1))
            )
        )
        lessons = await prior_lessons(
            self._pattern_store, min_observations=self._min_lesson_observations
        )
        if mode == "parallel":
            finals = await run_parallel(run, author, base_probes, lessons)
        else:
            finals = await run_sequential(run, author, base_probes, lessons)

        choice, adopted_label, adopted = await self._select(
            run, author, base_probes, finals, source
        )
        changed = adopted != base_bundle
        verdicts, lesson, pattern_id = await self._reflect(
            run,
            author,
            base_probes,
            choice,
            adopted_label,
            changed_components(base_bundle, adopted),
        )
        if changed:
            self._audit(run, mode, adopted_label, adopted, choice)
        adopted_probe = run.probes.get(adopted_label)
        return RefinementReport(
            task=task,
            mode=mode,
            k=k,
            base=base_bundle,
            stages=tuple(run.stages),
            probes=run.probes,
            finals=tuple(stage.label for stage in finals),
            choice=choice,
            adopted_label=adopted_label,
            adopted=adopted,
            changed=changed,
            output=adopted_probe.output if adopted_probe is not None else "",
            overlap=overlap([stage.bundle for stage in finals]),
            edit_verdicts=verdicts,
            lesson=lesson,
            pattern_id=pattern_id,
            executions=run.executions,
            llm_calls=author.llm_calls,
            cost_usd=round(sum(p.cost_usd for p in run.probes.values()), 6),
        )

    async def _select(
        self,
        run: RunState,
        author: Author,
        base_probes: Sequence[Probe],
        finals: Sequence[Stage],
        source: str,
    ) -> tuple[BlindChoice | None, str, Bundle]:
        """Choose the delivered result blind; return ``(choice, label, bundle)``."""
        delivered_base = [probe for probe in base_probes if probe.delivered]
        neutral = delivered_base[0].label if delivered_base else ""
        candidates: dict[str, str] = {}
        if self._select_from == "mixed":
            candidates |= {probe.label: probe.output for probe in delivered_base}
        composed: dict[str, Bundle] = {}
        # A composed bundle equal to the base has no run of its own (the base
        # runs stand for it), so it never reaches the pool a second time.
        seen: set[BundleKey] = set()
        for stage in finals:
            probe = run.probes.get(stage.label)
            key = bundle_key(stage.bundle)
            if key in seen or probe is None or not probe.delivered:
                continue
            seen.add(key)
            composed[stage.label] = stage.bundle
            candidates[stage.label] = probe.output
        if not composed:
            return None, neutral, run.base

        choice = await select_blind(
            run.task,
            candidates,
            source=source,
            fallback_label=neutral if neutral in candidates else None,
            llm_service=author.service(),
            model=self._model,
            task_category=self._task_category,
        )
        if choice.decided_by in ("judge", "fallback"):
            author.llm_calls += 1
        if not choice.ok or choice.decided_by == "fallback":
            # Nobody judged the results. An unjudged change is not adopted,
            # whichever candidate the fallback happened to name.
            return choice, neutral, run.base
        if choice.label in composed:
            # A change is adopted for what it changed. A composed bundle that
            # delivered exactly what an unchanged run delivered showed no
            # benefit on this task, and standing text is never free.
            chosen = candidates[choice.label].strip()
            for probe in delivered_base:
                if probe.output.strip() == chosen:
                    return choice, probe.label, run.base
        return choice, choice.label, composed.get(choice.label, run.base)

    async def _reflect(
        self,
        run: RunState,
        author: Author,
        base_probes: Sequence[Probe],
        choice: BlindChoice | None,
        adopted_label: str,
        adopted_changes: Sequence[str],
    ) -> tuple[tuple[EditVerdict, ...], Lesson | None, str | None]:
        """Record what each edit did; keep and store a lesson the record supports."""
        if not any(s.changed and s.label in run.probes for s in run.stages):
            return (), None, None
        if choice is None:
            adoption = (
                "No edited configuration produced a result to compare, so the "
                "unchanged configuration was kept."
            )
        else:
            ids = ", ".join(
                f"{anon} is run {label}" for anon, label in choice.id_map.items()
            )
            adoption = (
                f"The result of run {adopted_label} was delivered "
                f"(decided by: {choice.decided_by}). In the reasoning below, {ids}."
                f"\n{choice.why or choice.error}"
            )
        reflection = await reflect(
            author,
            self._surface,
            task=run.task,
            base=run.base,
            base_probes=base_probes,
            pool=run.evidence(run.stages),
            adoption=adoption,
        )
        if reflection is None:
            return (), None, None
        reflection = consistent_with_adoption(reflection, adopted=adopted_changes)
        lesson = supported_lesson(reflection)
        pattern_id: str | None = None
        if lesson is not None and self._pattern_store is not None:
            try:
                stored = await self._pattern_store.upsert(lesson_pattern(lesson))
            except Exception as exc:  # the lesson stays on the report either way
                logger.warning(
                    "refinement_lesson_not_stored error_type=%s", type(exc).__name__
                )
            else:
                pattern_id = stored.id
        return tuple(reflection.edits), lesson, pattern_id

    def _audit(
        self,
        run: RunState,
        mode: str,
        adopted_label: str,
        adopted: Mapping[str, str],
        choice: BlindChoice | None,
    ) -> None:
        """Put the proposed change on the self-modification trail (never raises)."""
        from baselith.core.observability.audit import AuditEventType
        from baselith.core.observability.self_modify import audit_self_modification

        changed = changed_components(run.base, adopted)
        audit_self_modification(
            AuditEventType.SELF_MODIFY_PROPOSE,
            resource="agent_config:" + _digest(repr(bundle_key(run.base))),
            action="refinement.propose",
            before={
                name: _digest(run.base[name]) for name in changed if name in run.base
            },
            after={name: _digest(adopted[name]) for name in changed if name in adopted},
            reason=(
                f"blind selection delivered the result of {adopted_label} "
                f"({choice.decided_by if choice is not None else 'none'})"
            ),
            actor="system:contrastive_refiner",
            details={"mode": mode, "k": run.k, "changed": list(changed)},
        )
