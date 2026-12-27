"""Agents as tools: hand a task to a specialist agent from inside another agent's loop.

    from baselith.core.agent import Agent
    from baselith.core.agent.as_tool import agent_tool

    researcher = Agent(system_prompt="You research.", tools=[search])
    planner = Agent(
        tools=[agent_tool(researcher, name="researcher", description="Research a topic.")]
    )

The wrapper is an ordinary :class:`~baselith.core.reasoning.react.ToolDefinition`:
it goes through the same argument validation, approval gate, idempotency
ledger, checkpoint step and untrusted-output envelope as any other tool, and
the calling model sees one tool that takes a ``task`` (and optional
``context``). What it adds is what nesting needs:

* **A derived autonomy category.** The wrapper is exactly as dangerous as the
  most dangerous tool of the agent behind it, never ``read_only`` by default.
  A category written by hand may raise that, and lowers it only with
  ``allow_lower_category=True``.
* **Depth and cycle guard.** An agent that is already running higher up the
  call chain is refused (``agent_cycle``), and so is a chain deeper than
  ``max_depth`` (capped by ``ORCHESTRATOR_AGENT_TOOL_MAX_DEPTH``). Both reach
  the calling model as a tool error it can act on, not as an exception.
* **One budget.** The nested run charges the budget it runs under, once, on
  top of any caps of its own. If *its* caps run out the model is told; if the
  enclosing budget ran out the run ends, as it would for any other tool.
* **Run control passes through.** A nested agent that reaches an approval gate
  pauses the *outer* run durably; it is not reported to the model as an error.
* **A child checkpoint scope.** Under a checkpoint the nested agent's model
  turns and tool calls are recorded under a scope of the call, so a resume
  replays them (the way a crew replays its tasks).

The approval policy a nested agent follows is the one in force around it: a
request's policy inside an orchestrated request, the calling agent's own
policy when that agent is standalone, otherwise the destructive-tool guard.

Importing this module costs nothing at startup; the package ``__init__`` does
not import it.
"""

from __future__ import annotations

import copy
import json
import re
from typing import TYPE_CHECKING, Any, Final

from baselith.core.agent._nested import (
    AGENT_TOOL_ATTR,
    chain_depth,
    is_running,
    nested_checkpoint,
)
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.autonomy import (
    ALL_CATEGORIES,
    DESTRUCTIVE,
    EXTERNAL_SIDE_EFFECT,
    MUTATING,
    READ_ONLY,
    SELF_MODIFY,
)
from baselith.core.orchestration.limits import BudgetExceededError
from baselith.core.plugins.result import SkillResult, fail, ok
from baselith.core.reasoning.react_failure import control_flow_errors
from baselith.core.reasoning.react_types import ToolDefinition

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.agent.agent import Agent

logger = get_logger(__name__)

__all__ = ["agent_tool", "derived_category"]

#: How restrictive each category is; a wrapper is never below its nested tools.
_RESTRICTIVENESS: Final[dict[str, int]] = {
    READ_ONLY: 0,
    MUTATING: 1,
    EXTERNAL_SIDE_EFFECT: 2,
    SELF_MODIFY: 3,
    DESTRUCTIVE: 4,
}

_NAME_RE: Final = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

#: The arguments the calling model fills in.
_DEFAULT_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "task": {
            "type": "string",
            "description": "What the agent must do, with everything it needs to do it.",
        },
        "context": {
            "type": "string",
            "description": "Optional background the task depends on.",
        },
    },
    "required": ["task"],
    "additionalProperties": False,
}


def derived_category(agent: Agent[Any]) -> str:
    """The autonomy category an agent's tools add up to: the most restrictive of them.

    A tool whose author never declared a category counts as ``destructive``
    (the default), and stays *undeclared* in the result when nothing declared
    outranks it, so the wrapper is governed like that tool is. An agent with no
    tools can change nothing and answers ``read_only``.

    Args:
        agent: The agent a wrapper would run.

    Returns:
        One of the autonomy categories.
    """
    from baselith.core.orchestration._categories import UNDECLARED_DESTRUCTIVE

    best = READ_ONLY
    undeclared_only = False
    for tool in agent._tools.values():
        category = tool.normalized_category()
        rank = _RESTRICTIVENESS[category]
        if rank > _RESTRICTIVENESS[best]:
            best, undeclared_only = str(category), not tool.category_declared
        elif rank == _RESTRICTIVENESS[best] and tool.category_declared:
            undeclared_only = False
    return UNDECLARED_DESTRUCTIVE if best == DESTRUCTIVE and undeclared_only else best


def _prompt(arguments: dict[str, Any]) -> str:
    """The nested agent's prompt, from what the calling model passed."""
    task = arguments.get("task")
    body = task if isinstance(task, str) else json.dumps(arguments, default=str)
    background = arguments.get("context")
    if isinstance(background, str) and background.strip():
        return f"{body}\n\nContext:\n{background}"
    return body


def _ceiling() -> int:
    from baselith.core.config.orchestration import get_orchestration_config

    return int(get_orchestration_config().agent_tool_max_depth)


def _ambient_within_caps() -> bool:
    """Whether the budget this call runs under is itself still inside its caps."""
    from baselith.core.orchestration.budget_context import get_active_budget

    budget = get_active_budget()
    return budget is None or budget.exhausted() is None


def _output_data(result: Any) -> Any:
    dump = getattr(result.output, "model_dump", None)
    return dump(mode="json") if callable(dump) else result.text


def agent_tool(
    agent: Agent[Any],
    *,
    name: str,
    description: str,
    input_schema: dict[str, Any] | None = None,
    category: str | None = None,
    allow_lower_category: bool = False,
    concurrent: bool | None = None,
    allow_ungated: bool = False,
    max_depth: int = 3,
) -> ToolDefinition:
    """Expose ``agent`` as a tool another agent can call.

    Args:
        agent: The agent to run. Its own tools, policy, model and
            ``loop_limits`` are the ones that apply to the nested run; the
            enclosing budget is charged on top of its caps.
        name: The tool's name as the calling model sees it (letters, digits,
            ``_`` and ``-``, up to 64 characters).
        description: What the agent is for, written for the calling model.
        input_schema: A JSON Schema object for the arguments, when the default
            ``{"task": str, "context": str}`` does not fit. The nested prompt
            is its ``task`` string when it has one (plus ``context``), else the
            arguments as JSON.
        category: An autonomy category to declare. It may raise what the nested
            agent's tools require, and lowers it only with
            ``allow_lower_category``.
        allow_lower_category: Accept a ``category`` below the derived one,
            which exempts calls from approvals the nested tools would need.
        concurrent: ``True`` when this agent may work at the same time as the
            other calls of a turn, for specialists that do not touch the same
            things. Left ``None``, only a ``read_only`` one does.
        allow_ungated: Accept an agent built with ``autonomy_policy=None``,
            which runs its tools with the approval gate switched off.
        max_depth: How deep a chain of nested agents may go below the agent
            that started the run. Capped by
            ``ORCHESTRATOR_AGENT_TOOL_MAX_DEPTH``.

    Returns:
        The tool, ready to pass in another agent's ``tools``. The calling
        agent's ``tool_timeout`` bounds one nested run; raise it for agents
        that take several model turns.

    Raises:
        ValueError: A malformed name, schema, category or depth; a category
            below the derived one without ``allow_lower_category``; or an
            ungated agent without ``allow_ungated``.
    """
    if not _NAME_RE.fullmatch(name):
        raise ValueError(f"agent tool name {name!r} must match {_NAME_RE.pattern}")
    if max_depth < 1:
        raise ValueError("max_depth must be at least 1")
    if input_schema is not None and input_schema.get("type") != "object":
        raise ValueError("input_schema must be a JSON Schema of type 'object'")
    if (
        getattr(agent, "_autonomy_policy", None) is None
        and not getattr(agent, "_guard_destructive", True)
        and not allow_ungated
    ):
        raise ValueError(
            "this agent was built with autonomy_policy=None, so its tools run with "
            "no approval gate; pass allow_ungated=True to expose it as a tool anyway"
        )
    required = derived_category(agent)
    declared = required
    if category is not None:
        if category not in ALL_CATEGORIES:
            raise ValueError(f"unknown category {category!r}")
        if (
            _RESTRICTIVENESS[category] < _RESTRICTIVENESS[required]
            and not allow_lower_category
        ):
            raise ValueError(
                f"category {category!r} is below {required!r}, which the nested "
                "agent's tools require; pass allow_lower_category=True to accept it"
            )
        declared = category

    async def _run(**arguments: Any) -> SkillResult:
        limit = min(max_depth, _ceiling())
        if is_running(agent):
            return fail(
                f"agent {name!r} is already running higher up this call chain",
                error_code="agent_cycle",
            )
        if chain_depth() > limit:
            return fail(
                f"agents may be nested at most {limit} deep; do this directly "
                "or answer with what you have",
                error_code="agent_depth_exceeded",
            )
        try:
            with nested_checkpoint(name, arguments) as scope:
                result = await agent.run(_prompt(arguments), checkpoint=scope)
        except control_flow_errors() as exc:
            if isinstance(exc, BudgetExceededError) and _ambient_within_caps():
                # The nested agent's own caps ran out; the enclosing budget
                # did not, so this is a failure the calling model can handle.
                return fail(
                    f"agent {name!r} ran out of its budget ({exc.reason})",
                    error_code="agent_budget_exceeded",
                )
            raise
        except Exception as exc:
            logger.warning(f"agent tool {name} failed: {exc}")
            return fail(
                f"agent {name!r} failed: {type(exc).__name__}: {exc}",
                error_code="agent_failed",
            )
        return ok(
            data={
                "output": _output_data(result),
                "tool_calls": list(result.tool_calls_made),
                "iterations": result.iterations,
            },
            snapshot=result.text,
        )

    setattr(_run, AGENT_TOOL_ATTR, agent)
    return ToolDefinition(
        name=name,
        fn=_run,
        description=description,
        parameters=copy.deepcopy(input_schema or _DEFAULT_SCHEMA),
        category=declared,
        concurrent=concurrent,
    )
