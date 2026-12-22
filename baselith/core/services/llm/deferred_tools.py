"""Which tools a model turn is given when some are loaded on demand.

A deferred tool (:attr:`LLMToolSpec.deferred
<baselith.core.services.llm.tool_calling.LLMToolSpec.deferred>`) stays in the
request's tool list for the whole run, and the conversation says which ones a
search has loaded (:attr:`ToolResultBlock.loaded_tools
<baselith.core.services.llm.messages.ToolResultBlock.loaded_tools>`). From those
two, each provider gets what it can use:

* one that defers natively gets the list unchanged. The tools ahead of the
  conversation never vary, so its prompt cache and the thinking blocks tied to
  them stay valid;
* any other gets the tools always shown, the deferred ones suggested for the
  request (:attr:`LLMToolSpec.suggested
  <baselith.core.services.llm.tool_calling.LLMToolSpec.suggested>`), then the
  loaded ones in the order they were loaded.

Nothing is remembered between turns, so a resumed run and a fallback provider that
takes over half-way are given the right tools too.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import replace
from typing import Any

from baselith.core.services.llm.messages import Message, ToolResultBlock
from baselith.core.services.llm.tool_calling import LLMToolSpec

__all__ = ["mark_suggested", "offered_tools", "tools_for_turn"]


def _deferred(tools: Sequence[LLMToolSpec] | None) -> bool:
    return any(getattr(spec, "deferred", False) is True for spec in tools or ())


def mark_suggested(
    tools: list[LLMToolSpec] | None, names: Collection[str]
) -> list[LLMToolSpec] | None:
    """``tools``, with the deferred ones in ``names`` marked as suggested."""
    if not tools or not names:
        return tools
    return [
        replace(spec, suggested=True) if spec.deferred and spec.name in names else spec
        for spec in tools
    ]


def offered_tools(
    tools: list[LLMToolSpec] | None, messages: Sequence[Message]
) -> list[LLMToolSpec] | None:
    """The tools shown to a provider that cannot defer: visible, suggested, loaded."""
    if not tools or not _deferred(tools):
        return tools
    hidden = {spec.name: spec for spec in tools if spec.deferred}
    suggested = [name for name, spec in hidden.items() if spec.suggested]
    loaded = (
        name
        for message in messages
        for block in message.content
        if isinstance(block, ToolResultBlock)
        for name in block.loaded_tools
        if name in hidden
    )
    return [
        *(spec for spec in tools if not spec.deferred),
        *(
            replace(hidden[name], deferred=False, suggested=False)
            for name in dict.fromkeys([*suggested, *loaded])
        ),
    ]


def tools_for_turn(
    provider: Any,
    model: str,
    tools: list[LLMToolSpec] | None,
    messages: Sequence[Message],
) -> list[LLMToolSpec] | None:
    """The tools to send to ``provider`` for the next turn of ``messages``.

    A provider defers natively when its ``supports_deferred_tools(model)`` is
    ``True`` (identity-checked: a test double answers with a truthy mock). It is
    never sent a list with nothing but deferred tools, which Anthropic refuses.
    """
    if not tools or not _deferred(tools):
        return tools
    supports = getattr(provider, "supports_deferred_tools", None)
    if (
        callable(supports)
        and supports(model) is True
        and any(not spec.deferred for spec in tools)
    ):
        return tools
    return offered_tools(tools, messages)
