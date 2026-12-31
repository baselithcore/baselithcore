"""The state of one refinement, and the two ways it spends its budget.

``parallel`` spends ``k`` on width: ``k`` independent proposals per lens from
the same evidence, then ``k`` independent composers. ``sequential`` spends it
on depth: ``k`` rounds, each proposing against the previous checkpoint with
every earlier round in view. Both stay within ``4k`` runs of the task, because
a bundle equal to the base is never re-run and a bundle that already has a run
reuses it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass, field

from baselith.core.observability.logging import get_logger
from baselith.core.optimization.refinement.rendering import Evidence
from baselith.core.optimization.refinement.stages import Author
from baselith.core.optimization.refinement.types import (
    Bundle,
    Executor,
    Lens,
    Probe,
    Stage,
)

logger = get_logger(__name__)

__all__ = ["BundleKey", "RunState", "bundle_key", "run_parallel", "run_sequential"]

BundleKey = tuple[tuple[str, str], ...]


def bundle_key(bundle: Mapping[str, str]) -> BundleKey:
    """A hashable identity for a bundle's exact content."""
    return tuple(sorted(bundle.items()))


@dataclass
class RunState:
    """The mutable state of one refinement."""

    task: str
    base: Bundle
    k: int
    executor: Executor
    gate: asyncio.Semaphore
    probes: dict[str, Probe] = field(default_factory=dict)
    stages: list[Stage] = field(default_factory=list)
    executions: int = 0

    async def bounded[T](self, work: Awaitable[T]) -> T:
        """Await ``work`` under the run's concurrency bound."""
        async with self.gate:
            return await work

    def evidence(self, stages: Sequence[Stage]) -> list[Evidence]:
        """Each stage with the run of its bundle, when it has one."""
        return [(stage, self.probes.get(stage.label)) for stage in stages]

    async def execute(self, label: str, bundle: Bundle) -> Probe:
        """Run the task once under ``bundle``; a failure is a probe, not a raise."""
        async with self.gate:
            try:
                execution = await self.executor(dict(bundle), self.task)
                probe = Probe(
                    label=label,
                    output=execution.output,
                    trajectory=execution.trajectory,
                    delivered=bool(execution.output.strip()),
                    cost_usd=execution.cost_usd,
                )
            except Exception as exc:  # the executor is caller code: record, go on
                logger.warning("refinement_execution_failed label=%s", label)
                probe = Probe(label=label, error=f"{type(exc).__name__}: {exc}"[:400])
        self.probes[label] = probe
        self.executions += 1
        return probe

    async def probe_stages(self, stages: Sequence[Stage]) -> None:
        """Run each stage's bundle unless the same bundle already has a run.

        A bundle equal to the base is never re-run (the base runs are its
        evidence), and one equal to an earlier stage's reuses that stage's
        run at no cost.
        """
        probed: dict[BundleKey, str] = {
            bundle_key(stage.bundle): stage.label
            for stage in self.stages
            if stage.label in self.probes
        }
        base = bundle_key(self.base)
        fresh: list[Stage] = []
        reused: list[tuple[Stage, str]] = []
        for stage in stages:
            key = bundle_key(stage.bundle)
            if key == base:
                continue
            if key in probed:
                reused.append((stage, probed[key]))
                continue
            probed[key] = stage.label
            fresh.append(stage)
        await asyncio.gather(
            *(self.execute(stage.label, stage.bundle) for stage in fresh)
        )
        for stage, origin in reused:
            self.probes[stage.label] = self.probes[origin].model_copy(
                update={"label": stage.label, "cost_usd": 0.0}
            )


async def run_parallel(
    run: RunState, author: Author, base_probes: Sequence[Probe], lessons: str
) -> list[Stage]:
    """Width: ``k`` proposals per lens from shared evidence, then ``k`` composers."""
    k = run.k
    position = (
        f"You are one of {k} authors on this lens, working independently from "
        "the same runs and never shown the others."
    )
    proposals = list(
        await asyncio.gather(
            *(
                run.bounded(
                    author.propose(
                        label=f"{lens.value}{index}",
                        lens=lens,
                        task=run.task,
                        parent_label="base",
                        parent=run.base,
                        parent_probes=base_probes,
                        lessons=lessons,
                        position=position if k > 1 else "",
                    )
                )
                for index in range(1, k + 1)
                for lens in Lens
            )
        )
    )
    await run.probe_stages(proposals)
    run.stages.extend(proposals)
    if not any(stage.changed for stage in proposals):
        return []

    bundles = {"base": run.base, **{s.label: s.bundle for s in proposals}}
    composer_position = (
        f"You are one of {k} composers working from this same evidence "
        "without seeing the others. Do not aim for the consensus answer: "
        "commit to the configuration you can defend."
    )
    finals = list(
        await asyncio.gather(
            *(
                run.bounded(
                    author.compose(
                        label=f"final{index}",
                        task=run.task,
                        parent_label="base",
                        parent=run.base,
                        parent_probes=base_probes,
                        pool=run.evidence(proposals),
                        bundles=bundles,
                        lessons=lessons,
                        position=composer_position if k > 1 else "",
                    )
                )
                for index in range(1, k + 1)
            )
        )
    )
    await run.probe_stages(finals)
    run.stages.extend(finals)
    return finals


async def run_sequential(
    run: RunState, author: Author, base_probes: Sequence[Probe], lessons: str
) -> list[Stage]:
    """Depth: ``k`` rounds, each editing the previous checkpoint."""
    k = run.k
    current_label, current = "base", run.base
    bundles: dict[str, Bundle] = {"base": run.base}
    checkpoints: list[Stage] = []
    for round_no in range(1, k + 1):
        history = run.evidence(run.stages)
        # A checkpoint is judged by its own run. One equal to the base has
        # none: the base runs stand for it, as they do in the first round.
        own = run.probes.get(current_label)
        parent_probes = [own] if own is not None else list(base_probes)
        origin_probes = list(base_probes) if own is not None else []
        if round_no == 1:
            position = ""
        elif current_label == "base":
            position = (
                f"This is round {round_no} of {k}. No earlier round changed "
                "anything, so you are still editing the original configuration."
            )
        else:
            position = (
                f"This is round {round_no} of {k}. You are editing the "
                "checkpoint the previous round produced, not the original "
                "configuration, and keeping it means keeping that checkpoint."
            )
        proposals = list(
            await asyncio.gather(
                *(
                    run.bounded(
                        author.propose(
                            label=f"{lens.value}{round_no}",
                            lens=lens,
                            task=run.task,
                            parent_label=current_label,
                            parent=current,
                            parent_probes=parent_probes,
                            origin_probes=origin_probes,
                            history=history,
                            lessons=lessons,
                            position=position,
                        )
                    )
                    for lens in Lens
                )
            )
        )
        await run.probe_stages(proposals)
        run.stages.extend(proposals)
        bundles |= {stage.label: stage.bundle for stage in proposals}
        if not any(stage.changed for stage in run.stages):
            continue

        last = round_no == k
        checkpoint = await author.compose(
            label=f"checkpoint{round_no}",
            task=run.task,
            parent_label=current_label,
            parent=current,
            parent_probes=parent_probes,
            origin_probes=origin_probes,
            pool=run.evidence(run.stages),
            bundles=bundles,
            lessons=lessons,
            position=(
                f"You are composing checkpoint {round_no} of {k}. "
                + (
                    "It is the last: compose it from the whole history. You "
                    "may restore an earlier checkpoint, or take an edit "
                    "passed over earlier if a later run now argues for it."
                    if last
                    else "The next round will build on it."
                )
                if k > 1
                else ""
            ),
        )
        await run.probe_stages([checkpoint])
        run.stages.append(checkpoint)
        checkpoints.append(checkpoint)
        bundles[checkpoint.label] = checkpoint.bundle
        current_label, current = checkpoint.label, checkpoint.bundle
    return checkpoints
