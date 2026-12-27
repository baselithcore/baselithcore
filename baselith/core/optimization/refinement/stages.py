"""Authoring a bundle from run evidence: proposals and compositions.

Both kinds of stage follow the same contract — "model proposes, code
disposes":

1. the evidence is rendered as *data*: every run, every candidate text and
   every lesson is cleaned, bounded and placed in the untrusted-content
   envelope, because each of them is something a model wrote or a tool
   returned;
2. the model answers with a typed object naming only what it changes, and (for
   a composition) *where* each component comes from, so text the code already
   holds is never echoed back;
3. the code builds the bundle, checks it against the surface, and on a problem
   — an unreadable answer included — asks once more with the problems stated;
4. a stage that still has no valid answer inherits its parent unchanged and
   says so. Refinement never ends worse than it started because an author
   failed, whatever the failure was: a provider error, a spent budget, a
   broken prompt override or a caller's check that raises all end the same
   way.

One attempt is one model request: the typed call's own repair re-prompt is
switched off here, because step 3 is that repair and it also carries the
surface's reasons.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final, Literal

from pydantic import BaseModel

from baselith.core.observability.logging import get_logger
from baselith.core.optimization.refinement.rendering import (
    Evidence,
    frame,
    name_for_prompt,
    render_bundle,
    render_candidates,
    render_probes,
    render_surface,
)
from baselith.core.optimization.refinement.surface import (
    ExtraCheck,
    apply_edits,
    bundle_problems,
    changed_components,
)
from baselith.core.optimization.refinement.types import (
    Bundle,
    Composition,
    Lens,
    Probe,
    Proposal,
    Stage,
    Surface,
)
from baselith.core.orchestration.tool_output import UNTRUSTED_OUTPUT_SYSTEM_RULE
from baselith.core.prompts.catalog import resolve_catalog_prompt
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.typed import generate_typed

logger = get_logger(__name__)

__all__ = ["STAGE_ATTEMPTS", "Author"]

#: Model requests a stage may spend before it inherits its parent.
STAGE_ATTEMPTS: Final = 2
#: Characters kept of one note an author attached to a change.
_MAX_NOTE_CHARS: Final = 300
_NO_LESSONS: Final = "(none recorded yet)"
_UNREADABLE: Final = (
    "your previous answer could not be read as the requested structure; "
    "answer again with exactly the fields asked for and nothing around them"
)

_LENS_PROMPT: Final[dict[Lens, str]] = {
    Lens.PROCEDURE: "refinement_lens_procedure",
    Lens.DOMAIN: "refinement_lens_domain",
}


def _from_proposal(
    parent: Mapping[str, str], answer: Proposal
) -> tuple[Bundle, tuple[str, ...], list[str]]:
    """Build the proposed bundle; an edit that names no run moment is a problem."""
    if answer.keep_base or not answer.edits:
        return dict(parent), (), []
    problems = [
        f"the edit to {name_for_prompt(edit.component)} names no moment in a "
        "run; say which run did what, or drop the edit"
        for edit in answer.edits
        if not edit.moment.strip()
    ]
    notes = tuple(
        f"{edit.component.strip()}: {edit.moment.strip()}"[:_MAX_NOTE_CHARS]
        for edit in answer.edits
        if edit.moment.strip()
    )
    return apply_edits(parent, answer.edits), notes, problems


def _from_composition(
    parent: Mapping[str, str], answer: Composition, bundles: Mapping[str, Bundle]
) -> tuple[Bundle, tuple[str, ...], list[str]]:
    """Build the composed bundle from decisions that name a source per component."""
    if answer.keep_base or not answer.decisions:
        return dict(parent), (), []
    known = {label.lower(): label for label in bundles}
    bundle = dict(parent)
    notes: list[str] = []
    problems: list[str] = []
    for decision in answer.decisions:
        name = decision.component.strip()
        shown = name_for_prompt(name)
        source = decision.source.strip().strip("`'\"").lower()
        if source == "merged":
            if not decision.text.strip():
                problems.append(
                    f"{shown}: the source is merged but the text is empty; "
                    "write the complete merged text, or name a candidate"
                )
                continue
            bundle[name] = decision.text
        elif source in known:
            taken = bundles[known[source]]
            if name in taken:
                bundle[name] = taken[name]
            elif name in bundle:
                # The source does not hold it: taking it from there removes it.
                del bundle[name]
            else:
                problems.append(
                    f"{shown}: `{known[source]}` holds no such component, and "
                    "neither does the configuration you start from; check the name"
                )
                continue
        else:
            problems.append(
                f"{shown}: {name_for_prompt(decision.source)} is not a source; "
                f"use one of {', '.join(bundles)}, or merged"
            )
            continue
        if bundle.get(name) != parent.get(name) and not decision.evidence.strip():
            problems.append(
                f"the decision on {shown} cites no evidence; name the moment "
                "in a run that decided it, or leave the component as it is"
            )
        notes.append(
            f"{name} <- {source}: {decision.evidence.strip()}"[:_MAX_NOTE_CHARS]
        )
    return bundle, tuple(notes), problems


class Author:
    """Runs proposal and composition stages against one surface.

    Args:
        surface: The editable surface every authored bundle must respect.
        llm_service: LLM override; defaults to the shared service.
        model: Model override for the authoring calls.
        task_category: Routing category for the authoring calls.
        extra_check: The caller's own invariants on a bundle.
        origin: The bundle the refinement started from. A component put back
            to its text there is the operator's own writing and is not vetted
            as model-written.
        max_evidence_chars: Characters shown of each run output, trajectory
            and component (head and tail kept, the cut marked).

    Attributes:
        llm_calls: Model answers asked for so far. A stage attempt is exactly
            one request; a caller that passes ``retries`` to :meth:`ask` may
            spend that many more on top of each.
    """

    def __init__(
        self,
        surface: Surface,
        *,
        llm_service: Any | None = None,
        model: str | None = None,
        task_category: str | None = None,
        extra_check: ExtraCheck | None = None,
        origin: Mapping[str, str] | None = None,
        max_evidence_chars: int = 12_000,
    ) -> None:
        self._surface = surface
        self._llm_service = llm_service
        self._model = model
        self._task_category = task_category
        self._extra_check = extra_check
        self._origin = dict(origin or {})
        self.max_chars = max_evidence_chars
        self.llm_calls = 0

    def service(self) -> Any:
        """The LLM service the stages call (resolved on first use)."""
        if self._llm_service is None:
            from baselith.core.services.llm import get_llm_service

            self._llm_service = get_llm_service()
        return self._llm_service

    async def ask(
        self, prompt: str, response_model: type[BaseModel], *, retries: int = 0
    ) -> Any:
        """One typed model answer, counted; ``retries`` repair re-prompts on top."""
        self.llm_calls += 1
        return await generate_typed(
            self.service(),
            prompt,
            response_model,
            model=self._model,
            task_category=self._task_category,
            retries=retries,
        )

    def _common(
        self,
        task: str,
        parent: Mapping[str, str],
        parent_probes: Sequence[Probe],
        origin_probes: Sequence[Probe],
    ) -> dict[str, object]:
        evidence = render_probes(parent_probes, max_chars=self.max_chars)
        if origin_probes:
            # A later round edits a checkpoint: its own run is the evidence
            # for it, and the runs of the original are shown as what they are.
            evidence += (
                "\n\n## Runs of the original configuration `base`\n\n"
                "These ran the configuration the work started from, not the "
                "one shown above.\n\n"
                + render_probes(origin_probes, max_chars=self.max_chars)
            )
        return {
            "untrusted_rule": UNTRUSTED_OUTPUT_SYSTEM_RULE,
            "task": frame(task, source="task", max_chars=self.max_chars),
            "surface": render_surface(self._surface),
            "bundle": render_bundle(
                self._surface, parent, source="configuration", max_chars=self.max_chars
            ),
            "evidence": evidence,
        }

    async def propose(
        self,
        *,
        label: str,
        lens: Lens,
        task: str,
        parent_label: str,
        parent: Mapping[str, str],
        parent_probes: Sequence[Probe],
        origin_probes: Sequence[Probe] = (),
        history: Sequence[Evidence] = (),
        lessons: str = "",
        position: str = "",
    ) -> Stage:
        """Author one proposal through ``lens``, edited from ``parent``.

        ``parent_probes`` are the runs of ``parent`` itself. When ``parent``
        is a checkpoint, ``origin_probes`` are the runs of the original
        configuration, shown apart and labelled as such.
        """
        variables = self._common(task, parent, parent_probes, origin_probes)
        if history:
            variables["evidence"] = (
                f"{variables['evidence']}\n\n## Earlier rounds on this same work\n\n"
                + render_candidates(history, max_chars=self.max_chars)
            )
        variables |= {
            "lens": resolve_catalog_prompt(_LENS_PROMPT[lens]),
            "lessons": lessons or _NO_LESSONS,
            "position": position,
        }
        return await self._author(
            label=label,
            kind=lens.value,
            parent_label=parent_label,
            parent=parent,
            prompt_name="refinement_propose",
            variables=variables,
            response_model=Proposal,
            materialise=lambda answer: _from_proposal(parent, answer),
        )

    async def compose(
        self,
        *,
        label: str,
        task: str,
        parent_label: str,
        parent: Mapping[str, str],
        parent_probes: Sequence[Probe],
        pool: Sequence[Evidence],
        bundles: Mapping[str, Bundle],
        origin_probes: Sequence[Probe] = (),
        lessons: str = "",
        position: str = "",
    ) -> Stage:
        """Author one composition from ``pool``, starting from ``parent``.

        ``bundles`` maps every label a decision may name as a source to its
        bundle (the base, the parent and each candidate in ``pool``).
        ``parent_probes`` and ``origin_probes`` are as in :meth:`propose`.
        """
        variables = self._common(task, parent, parent_probes, origin_probes) | {
            "candidates": render_candidates(pool, max_chars=self.max_chars),
            "lessons": lessons or _NO_LESSONS,
            "labels": ", ".join(bundles),
            "position": position,
        }
        return await self._author(
            label=label,
            kind="compose",
            parent_label=parent_label,
            parent=parent,
            prompt_name="refinement_compose",
            variables=variables,
            response_model=Composition,
            materialise=lambda answer: _from_composition(parent, answer, bundles),
        )

    async def _author(
        self,
        *,
        label: str,
        kind: Literal["procedure", "domain", "compose"],
        parent_label: str,
        parent: Mapping[str, str],
        prompt_name: str,
        variables: dict[str, object],
        response_model: type[BaseModel],
        materialise: Callable[[Any], tuple[Bundle, tuple[str, ...], list[str]]],
    ) -> Stage:
        rejection = ""
        error = ""
        reason = "rejected"  # what the log may say; the text stays on the stage
        attempts = 0
        for _ in range(STAGE_ATTEMPTS):
            attempts += 1
            try:
                prompt = resolve_catalog_prompt(
                    prompt_name, {**variables, "rejection": rejection}
                )
                answer = await self.ask(prompt, response_model)
            except LLMProviderError as exc:
                # An answer that would not parse is one more thing to fix.
                error = f"the model gave no valid answer: {exc}"
                reason = "unreadable_answer"
                problems = [_UNREADABLE]
            except Exception as exc:  # budget stop, prompt override, transport
                error = f"the stage could not run: {type(exc).__name__}: {exc}"
                reason = f"could_not_run:{type(exc).__name__}"
                break
            else:
                bundle, notes, problems = materialise(answer)
                problems += bundle_problems(
                    self._surface,
                    bundle,
                    parent,
                    extra_check=self._extra_check,
                    origin=self._origin,
                )
                error = " | ".join(problems)
                reason = "rejected"
            if not problems:
                return Stage(
                    label=label,
                    kind=kind,
                    parent=parent_label,
                    bundle=bundle,
                    changed=changed_components(parent, bundle),
                    notes=notes,
                    attempts=attempts,
                )
            rejection = (
                "\n## Your previous answer was rejected\n\n"
                + "\n".join(f"- {problem}" for problem in problems)
                + "\n\nAnswer again with every point fixed. Changing nothing is "
                "still a valid answer."
            )
        logger.warning(
            "refinement_stage_fell_back label=%s attempts=%d reason=%s",
            label,
            attempts,
            reason,
        )
        return Stage(
            label=label,
            kind=kind,
            parent=parent_label,
            bundle=dict(parent),
            fell_back=True,
            error=error[:600],
            attempts=attempts,
        )
