"""How a typed agent describes its tools to the model.

:func:`build_tool_specs` turns the agent's tools into provider tool specs and
:func:`system_prompt_for` adds the untrusted-output rule to the system prompt
when the agent has tools. Split from :mod:`baselith.core.agent._tool_dispatch`
(module size cap), which re-exports both names.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from baselith.core.agent._strict_tools import strict_tool_parameters
from baselith.core.orchestration.tool_output import UNTRUSTED_OUTPUT_SYSTEM_RULE
from baselith.core.reasoning.tool_parameters import infer_tool_parameters
from baselith.core.services.llm.tool_calling import LLMToolSpec

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.reasoning.react import ToolDefinition

__all__ = ["build_tool_specs", "system_prompt_for"]


def build_tool_specs(
    tools: dict[str, ToolDefinition],
) -> list[LLMToolSpec] | None:
    """Describe the agent's tools for the model.

    The schema comes from :meth:`ToolDefinition.json_schema` rather than a
    second call to the inference helper, so the validator, the provider's tool
    definition and this spec all describe the tool identically.

    The autonomy category rides along as MCP-style annotations, derived from
    :meth:`ToolDefinition.normalized_category` — a typo'd category answers
    ``destructive`` there instead of raising deep inside the approval matrix.
    It was invisible before: the fact that decides whether a call needs human
    approval was not surfaced to whatever renders or reviews the tool list.

    A spec is ``strict`` only when its schema fits the strict dialect
    (:func:`~baselith.core.agent._strict_tools.strict_tool_parameters`).

    Args:
        tools: The agent's tools, keyed by name.

    Returns:
        list[LLMToolSpec] | None: The specs, or None when there are no tools
        (the providers take ``None`` to mean "no tool block at all").
    """
    if not tools:
        return None
    specs: list[LLMToolSpec] = []
    for tool in tools.values():
        category = tool.normalized_category()
        try:
            parameters = tool.json_schema()
        except Exception:  # pragma: no cover - uninspectable callable
            parameters = infer_tool_parameters(tool)
        strict_parameters = strict_tool_parameters(
            parameters, inferred=tool.parameters is None
        )
        specs.append(
            LLMToolSpec(
                name=tool.name,
                description=tool.description,
                parameters=strict_parameters or parameters,
                strict=strict_parameters is not None,
                deferred=tool.searchable,
                annotations={
                    "readOnlyHint": category == "read_only",
                    "destructiveHint": category == "destructive",
                },
            )
        )
    return specs


def system_prompt_for(system_prompt: str | None, has_tools: bool) -> str | None:
    """The system prompt to send, carrying the untrusted-content rule.

    Tool output reaches the model inside
    ``<untrusted_tool_output>`` markers; the envelope without the sentence that
    explains it is decoration. Stated once, and only when the agent has tools —
    a toolless run has nothing untrusted to warn about.

    Args:
        system_prompt: The caller's system prompt, if any.
        has_tools: Whether the agent exposes any tool.

    Returns:
        str | None: The prompt to send, or None when there is nothing to say.
    """
    if not has_tools:
        return system_prompt
    if system_prompt and UNTRUSTED_OUTPUT_SYSTEM_RULE in system_prompt:
        return system_prompt
    if not system_prompt:
        return UNTRUSTED_OUTPUT_SYSTEM_RULE
    return f"{system_prompt}\n\n{UNTRUSTED_OUTPUT_SYSTEM_RULE}"
