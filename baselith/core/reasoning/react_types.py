"""Data structures shared by the ReAct loop.

Kept separate from :mod:`baselith.core.reasoning.react` so the agent module stays
focused on the loop itself. Every name here is re-exported from
``baselith.core.reasoning.react`` — import from there, not from this module.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol

from baselith.core.orchestration._categories import (
    UNDECLARED_DESTRUCTIVE,
    UndeclaredCategory,
    category_declared,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.services.llm.tool_calling import ToolCall


class StepType(str, Enum):
    """Type of a single ReAct trace entry."""

    THOUGHT = "thought"
    ACTION = "action"
    OBSERVATION = "observation"
    FINAL_ANSWER = "final_answer"


@dataclass
class TraceStep:
    """
    One entry in the agent's reasoning trace.

    Attributes:
        step_type: The role this entry plays (Thought, Action, …).
        iteration: Loop counter when this step was produced.
        content: The textual content of the step.
        tool_name: Populated when ``step_type`` is ACTION.
        tool_args: Raw arguments string passed to the tool.
    """

    step_type: StepType
    iteration: int
    content: str
    tool_name: str | None = None
    tool_args: str | None = None

    def __str__(self) -> str:
        prefix = self.step_type.value.capitalize()
        if self.step_type is StepType.ACTION and self.tool_name:
            return (
                f"[iter={self.iteration}] {prefix}: {self.tool_name}({self.tool_args})"
            )
        return f"[iter={self.iteration}] {prefix}: {self.content}"


@dataclass
class ReActResult:
    """
    Complete output of a ReAct agent run.

    Attributes:
        final_answer: The answer produced by the agent.
        trace: Ordered list of Thought/Action/Observation steps.
        iterations_used: How many loop iterations were consumed.
        hit_limit: True when the run ended because ``max_iterations`` was reached.
        error: Machine-readable reason when the run ended on an infrastructure
            failure rather than an answer (``"llm_unavailable"`` when no LLM
            service could be resolved, ``"llm_error"`` when a call raised);
            ``None`` otherwise. ``final_answer`` then holds a user-safe
            message, not a model answer.
        history_shortened: Times the conversation was shortened because the
            provider said it was too long.
        user_text_cut: Whether something the user wrote was left out by that.
    """

    final_answer: str
    trace: list[TraceStep] = field(default_factory=list)
    iterations_used: int = 0
    hit_limit: bool = False
    error: str | None = None
    history_shortened: int = 0
    user_text_cut: bool = False

    def format_trace(self) -> str:
        """A human-readable representation of the run, for logs and display."""
        lines = [f"=== ReAct Trace ({self.iterations_used} iterations) ==="]
        lines += [str(step) for step in self.trace]
        if self.hit_limit:
            lines.append(
                "[WARNING] Iteration limit reached — answer may be incomplete."
            )
        lines.append(f"\nFinal Answer: {self.final_answer}")
        return "\n".join(lines)


# The default category: "destructive", undeclared (see baselith.core.orchestration._categories).
_UndeclaredCategory = UndeclaredCategory
_UNDECLARED_DESTRUCTIVE: str = UNDECLARED_DESTRUCTIVE


class ToolFinder(Protocol):
    """The searchable tools behind one search tool."""

    async def suggest(self, request: str) -> tuple[str, ...]:
        """Names worth showing from the start of a run that answers ``request``."""
        ...

    def loaded(self, observation: str) -> tuple[str, ...]:
        """Names a search made available, read from what the model was told.

        From the text and not from the search itself: a resumed run replays the
        recorded text without searching again, and loads the same tools.
        """
        ...


@dataclass
class ToolDefinition:
    """
    Descriptor for a tool the ReAct agent may call.

    Attributes:
        name: Identifier used in the prompt and parsed from LLM output.
        fn: Callable that executes the tool. May be sync or async.
        description: Short, human-readable explanation for the system prompt.
        parameters: Optional JSON-Schema object describing the tool's
            arguments, used by the native tool-calling loop. When None the
            schema is inferred from ``fn``'s signature.
        category: Autonomy category (read_only | mutating | destructive |
            external_side_effect) consulted by the approval gate. Defaults to
            the most *restrictive* category (``destructive``), so an
            undeclared tool is gated, never silently waved through. Declare
            ``read_only`` explicitly for side-effect-free tools.
        searchable: Leave the tool out of what the model is shown until a
            search loads it (:mod:`baselith.core.reasoning.tool_search`).
        finder: For the tool that finds the searchable ones, what it finds.
        concurrent: Whether a call may run while other calls of the same turn
            do. ``None`` (default) means only when the tool is ``read_only``
            (:mod:`baselith.core.reasoning.tool_ordering`).
        idempotent: Repeating the same call is harmless (the other side
            deduplicates it, or it sets a value instead of adding one). Only then
            is a tool with effects retried automatically, and run again after a
            call whose answer was lost
            (:mod:`baselith.core.orchestration.tool_effects`).
        required_scope: The scope (``"billing:write"``) an agent acting by
            delegation must have been granted to run the tool. Nothing for a
            caller that is not a delegation.
    """

    name: str
    fn: Callable[..., Any]
    description: str
    parameters: dict[str, Any] | None = None
    category: str = _UNDECLARED_DESTRUCTIVE
    searchable: bool = False
    finder: ToolFinder | None = None
    concurrent: bool | None = None
    idempotent: bool = False
    required_scope: str | None = None
    #: ``(fn, declared parameters as text, validator)``: the compiled argument
    #: validator and what it was built from (see ``react_schema``). Not part of
    #: the tool's identity, so never compared, shown or passed to ``__init__``.
    _validator_cache: tuple[Any, str | None, Any] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    @classmethod
    def of(cls, tool: Callable[..., Any] | ToolDefinition) -> ToolDefinition:
        """``tool`` itself, or a plain callable wrapped with the default category."""
        if isinstance(tool, ToolDefinition):
            return tool
        return cls(
            name=tool.__name__,
            fn=tool,
            description=inspect.getdoc(tool) or tool.__name__,
        )

    def json_schema(self) -> dict[str, Any]:
        """The JSON-Schema object describing this tool's arguments.

        An explicit ``parameters`` wins; otherwise the schema is inferred from
        ``fn``'s signature. Resolving it here — rather than at each call site —
        is what lets the argument validator, the native tool-spec builder and
        the LLM tool definition all describe the *same* tool the same way.
        """
        if self.parameters is not None:
            return self.parameters
        from baselith.core.reasoning.tool_parameters import infer_tool_parameters

        return infer_tool_parameters(self)

    @property
    def category_declared(self) -> bool:
        """Whether ``category`` was set by the author rather than defaulted.

        The value is ``"destructive"`` either way; the difference lets a
        consumer that must not break undeclared tools (the typed ``Agent``'s
        standalone guard) act only on tools explicitly marked destructive.
        """
        return category_declared(self.category)

    @property
    def is_read_only(self) -> bool:
        """Whether this tool declares itself free of side effects.

        The negative is what most callers want (gate it, ledger it, audit it),
        and the default category is the most restrictive one, so an undeclared
        tool answers ``False`` here.
        """
        from baselith.core.orchestration.autonomy import READ_ONLY

        return self.category == READ_ONLY

    @property
    def may_repeat(self) -> bool:
        """Whether running the same call again on a guess is harmless."""
        return self.idempotent or self.is_read_only

    def normalized_category(self) -> str:
        """The declared category, or the most restrictive one when unknown.

        Downstream consumers (the approval gate, the idempotency ledger, and
        the LLM tool spec that Task 12 annotates) must never see a category the
        policy matrix cannot resolve: an unrecognised value would otherwise
        raise deep inside the gate instead of simply being treated as unsafe.
        """
        from baselith.core.orchestration.autonomy import ALL_CATEGORIES

        # An unknown word is not a declaration either.
        return (
            self.category if self.category in ALL_CATEGORIES else UNDECLARED_DESTRUCTIVE
        )


async def suggested_tools(
    tools: Mapping[str, ToolDefinition], request: str
) -> tuple[str, ...]:
    """The searchable tools to show from the start of a run for ``request``."""
    for definition in tools.values():
        if definition.finder is not None:
            return await definition.finder.suggest(request)
    return ()


def loaded_tools(
    tools: Mapping[str, ToolDefinition], call: ToolCall, observation: str
) -> tuple[str, ...]:
    """The searchable tools a finished ``call`` made available to the model."""
    definition = tools.get(call.name)
    if definition is None or definition.finder is None:
        return ()
    return definition.finder.loaded(observation)


__all__ = [
    "ReActResult",
    "StepType",
    "ToolDefinition",
    "ToolFinder",
    "TraceStep",
    "loaded_tools",
    "suggested_tools",
]
