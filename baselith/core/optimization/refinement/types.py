"""Domain types for contrastive refinement of an agent's configuration.

The unit under refinement is a *bundle*: the named pieces of text an agent is
configured with (its system prompt, its standing rules, its tool guidance, a
skill body, …). A :class:`Surface` says which names exist and which of them
are always in context. Everything the refiner learns comes from *probes* —
executions of one task under one bundle — and a probe never carries a score:
the method works from what the runs did, not from a grade of them.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from enum import StrEnum
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from baselith.core.evaluation.blind_selection import BlindChoice

__all__ = [
    "Bundle",
    "ComposeDecision",
    "Composition",
    "Confidence",
    "EditVerdict",
    "Execution",
    "Executor",
    "Lens",
    "Lesson",
    "Mode",
    "Probe",
    "Proposal",
    "ProposedEdit",
    "Reflection",
    "RefinementReport",
    "Stage",
    "Surface",
    "Verdict",
]

#: ``{component name: text}`` — one agent configuration.
Bundle = dict[str, str]

#: What may follow an on-demand prefix. A component name is chosen by a model,
#: so it is held to a plain identifier before it is accepted anywhere.
_ON_DEMAND_NAME: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-/]{0,79}")

#: How a budget above one is spent: across independent attempts, or in rounds.
Mode = Literal["parallel", "sequential"]


class Lens(StrEnum):
    """The two independent views an edit is proposed through."""

    #: How the agent works: procedure, tool use, completion.
    PROCEDURE = "procedure"
    #: What a practitioner of the field knows.
    DOMAIN = "domain"


class Surface(BaseModel):
    """Which components a bundle may hold, and what each costs at run time.

    Attributes:
        always_on: Names of the components that are in context on every run.
            Their combined size is capped: standing text competes with the
            agent's own answer.
        on_demand_prefixes: Name prefixes of components loaded only when used
            (``"skills/"``). A name is on the surface when it is one of
            ``always_on``, or one of these followed by a plain identifier
            (letters, digits, ``_ . - /``, at most 80 characters).
        always_on_max_chars: Cap on the combined always-on text.
        max_component_chars: Cap on any single component.
        max_components: Cap on the number of components in a bundle.
    """

    model_config = ConfigDict(frozen=True)

    always_on: tuple[str, ...] = Field(min_length=1)
    on_demand_prefixes: tuple[str, ...] = ()
    always_on_max_chars: int = Field(default=12_000, ge=1)
    max_component_chars: int = Field(default=16_000, ge=1)
    max_components: int = Field(default=32, ge=1)

    def allows(self, name: str) -> bool:
        """True when ``name`` is a component this surface defines."""
        if name in self.always_on:
            return True
        return any(
            name.startswith(prefix)
            and _ON_DEMAND_NAME.fullmatch(name[len(prefix) :]) is not None
            for prefix in self.on_demand_prefixes
        )

    def always_on_text(self, bundle: Mapping[str, str]) -> str:
        """The always-on components of ``bundle``, joined in surface order."""
        return "\n\n".join(
            bundle[name] for name in self.always_on if bundle.get(name, "").strip()
        )


class Execution(BaseModel):
    """What an executor returns for one run of the task under one bundle.

    Attributes:
        output: The deliverable, as text. Empty means nothing was delivered.
        trajectory: What the agent did on the way (tool calls, observations,
            errors), as readable text. The more of it, the better the edits.
        cost_usd: What the run cost, when the executor knows.
    """

    model_config = ConfigDict(frozen=True)

    output: str
    trajectory: str = ""
    cost_usd: float = Field(default=0.0, ge=0.0)


#: ``(bundle, task) -> Execution`` — run the task once under that bundle.
Executor = Callable[[Mapping[str, str], str], Awaitable[Execution]]


class Probe(BaseModel):
    """One finished execution, as the refiner knows it. Never carries a score."""

    model_config = ConfigDict(frozen=True)

    label: str
    output: str = ""
    trajectory: str = ""
    delivered: bool = False
    error: str = ""
    cost_usd: float = 0.0


def _lowered(value: Any) -> Any:
    """Tolerate the casing and spacing a model gives an enumerated answer."""
    if isinstance(value, str):
        return value.strip().lower().replace(" ", "_").replace("-", "_")
    return value


class ProposedEdit(BaseModel):
    """One component a proposal changes, with the run moment that motivated it."""

    component: str
    action: Literal["set", "delete"] = "set"
    text: str = ""
    moment: str = ""

    _normalise = field_validator("action", mode="before")(_lowered)


class Proposal(BaseModel):
    """What a proposer returns."""

    keep_base: bool = False
    edits: list[ProposedEdit] = Field(default_factory=list)


class ComposeDecision(BaseModel):
    """Where one component of the composed bundle comes from, and why."""

    component: str
    source: str
    text: str = ""
    evidence: str = ""


class Composition(BaseModel):
    """What a composer returns."""

    keep_base: bool = False
    decisions: list[ComposeDecision] = Field(default_factory=list)


class Stage(BaseModel):
    """One authored bundle: a proposal or a composition, after validation.

    Attributes:
        label: Unique within a refinement (``procedure1``, ``final2``, …).
        kind: The lens of a proposal, or ``compose``.
        parent: Label of the bundle this one was edited from (``base`` or a
            checkpoint).
        bundle: The resulting bundle. Equal to the parent's when nothing
            changed.
        changed: Component names that differ from the parent.
        notes: The evidence the author attached to each change.
        fell_back: True when the author failed or its answer was rejected
            twice, and the parent bundle was inherited instead.
        error: Why it fell back, when it did.
        attempts: Model calls spent on this stage.
    """

    model_config = ConfigDict(frozen=True)

    label: str
    kind: Literal["procedure", "domain", "compose"]
    parent: str = "base"
    bundle: Bundle
    changed: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    fell_back: bool = False
    error: str = ""
    attempts: int = 0


class Verdict(StrEnum):
    """What the record shows an edit did."""

    HELPED = "helped"
    HURT = "hurt"
    NO_OBSERVED_EFFECT = "no_observed_effect"
    #: Several things changed at once, or one run stands behind the difference.
    CONFOUNDED = "confounded"


class Confidence(StrEnum):
    """How far a lesson is supported by the record."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class EditVerdict(BaseModel):
    """The observed effect of one edited component."""

    component: str
    candidates: list[str] = Field(default_factory=list)
    change: str = ""
    observed: str = ""
    verdict: Verdict

    _normalise = field_validator("verdict", mode="before")(_lowered)


class Lesson(BaseModel):
    """One transferable, evidence-backed operation on a configuration."""

    cue: str
    lesson: str
    evidence: str
    confidence: Confidence = Confidence.LOW

    _normalise = field_validator("confidence", mode="before")(_lowered)


class Reflection(BaseModel):
    """What the reflector returns."""

    edits: list[EditVerdict] = Field(default_factory=list)
    lesson: Lesson | None = None


class RefinementReport(BaseModel):
    """Everything one refinement did, and what it adopted.

    Attributes:
        task: The work the bundle was refined on.
        mode: ``parallel`` or ``sequential``.
        k: The budget the run was given.
        base: The bundle the refinement started from.
        stages: Every proposal and composition, in the order they were made.
        probes: Every execution, by label.
        finals: Labels of every composed bundle, in order. Only those with a
            delivered run of their own compete in the selection.
        choice: The blind selection over the delivered results; ``None`` when
            there was nothing to choose between.
        adopted_label: Label of the adopted bundle's probe (a ``base…`` label
            when the unchanged configuration was kept).
        adopted: The bundle to use from here on.
        changed: True when ``adopted`` differs from ``base``.
        output: The result delivered for ``task`` (the adopted probe's output).
        overlap: Mean pairwise line overlap of the finals, in ``[0, 1]``;
            ``1.0`` means every composer produced the same bundle, so the
            width explored nothing.
        edit_verdicts: What the record shows each edit did.
        lesson: The transferable lesson, when the record supports one.
        pattern_id: Id of the stored pattern the lesson became, when a pattern
            store was given.
        executions: Runs of the task spent.
        llm_calls: Model answers asked of proposers, composers, the selector
            and the reflector (the executor's own calls are not counted). The
            selector and the reflector may each have spent one repair
            re-prompt on top.
        cost_usd: Sum of the costs the executor reported.
    """

    model_config = ConfigDict(frozen=True)

    task: str
    mode: Mode
    k: int
    base: Bundle
    stages: tuple[Stage, ...] = ()
    probes: dict[str, Probe] = Field(default_factory=dict)
    finals: tuple[str, ...] = ()
    choice: BlindChoice | None = None
    adopted_label: str = ""
    adopted: Bundle
    changed: bool = False
    output: str = ""
    overlap: float = 1.0
    edit_verdicts: tuple[EditVerdict, ...] = ()
    lesson: Lesson | None = None
    pattern_id: str | None = None
    executions: int = 0
    llm_calls: int = 0
    cost_usd: float = 0.0
