"""Doubles shared by the agent-as-tool suites."""

from __future__ import annotations

from typing import Any

from baselith.core.reasoning.react import ToolDefinition
from baselith.core.services.llm.messages import (
    Message,
    TextBlock,
    ToolUseBlock,
)
from baselith.core.services.llm.tool_calling import LLMResult, ToolCall


class Died(BaseException):
    """The process dies mid-call (not an ``Exception``: nothing may absorb it)."""


DIE = object()


class Scripted:
    """A message-API service double that plays its turns in order.

    ``DIE`` raises :class:`Died` instead of answering. ``calls`` counts the
    model calls that really happened; ``sent`` keeps the history of each; a
    ``cost`` is charged to the ambient budget on every call, as ``LLMService``
    would.
    """

    def __init__(self, *turns: Any, cost: float = 0.0) -> None:
        self.cost = cost
        self.supports_messages = True
        self.supports_text_streaming = False
        self.calls = 0
        self.sent: list[list[Message]] = []
        self._turns = list(turns)

    async def generate_messages(self, messages: list[Message], **_: Any) -> Any:
        self.calls += 1
        self.sent.append(list(messages))
        if not self._turns:
            raise AssertionError("the agent asked for more turns than were queued")
        if self.cost:
            from baselith.core.orchestration.budget_context import get_active_budget

            budget = get_active_budget()
            if budget is not None:
                budget.charge(self.cost)
        turn = self._turns.pop(0)
        if turn is DIE:
            raise Died()
        if isinstance(turn, BaseException):
            raise turn
        return turn


def call(name: str, arguments: dict[str, Any], *, call_id: str | None = None) -> Any:
    """A model turn that asks for one tool."""
    tool_call = ToolCall(id=call_id or f"id-{name}", name=name, arguments=arguments)
    return LLMResult(
        tool_calls=[tool_call],
        stop_reason="tool_use",
        message=Message(
            role="assistant",
            content=[ToolUseBlock(id=tool_call.id, name=name, input=arguments)],
        ),
    )


def answer(text: str) -> Any:
    """A model turn that answers."""
    return LLMResult(
        text=text,
        stop_reason="end_turn",
        message=Message(role="assistant", content=[TextBlock(text=text)]),
    )


def tool(
    name: str, fn: Any, category: str | None = "read_only", description: str = "d"
) -> ToolDefinition:
    """A tool with an explicit category (``None`` leaves it undeclared)."""
    if category is None:
        return ToolDefinition(name=name, fn=fn, description=description)
    return ToolDefinition(name=name, fn=fn, description=description, category=category)


def last_observation(service: Scripted) -> str:
    """The last tool result the model saw, as text."""
    for message in reversed(service.sent[-1]):
        for block in message.content:
            if hasattr(block, "tool_use_id"):
                return str(block.content)
    raise AssertionError("no tool result was sent")
