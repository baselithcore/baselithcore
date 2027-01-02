"""Each action the model chooses in a browser task passes the tool gate."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from baselith.core.orchestration.autonomy import AutonomyPolicy
from baselith.core.orchestration.budget_context import (
    activate_budget,
    activate_request_gate,
    deactivate_budget,
    deactivate_request_gate,
)
from baselith.core.orchestration.hooks import (
    RedactArgs,
    get_tool_hook_registry,
    reset_tool_hook_registry,
)
from baselith.core.orchestration.limits import (
    BudgetExceededError,
    LoopBudget,
    LoopLimits,
)
from baselith.plugins.browser_agent import agent as browser_module
from baselith.plugins.browser_agent.agent import BrowserAgent
from baselith.plugins.browser_agent.types import (
    BrowserAction,
    BrowserActionType,
    PageState,
)

pytestmark = [pytest.mark.unit]

TYPE = BrowserAction(BrowserActionType.TYPE, selector="#to", value="bob@example.com")
CLICK = BrowserAction(BrowserActionType.CLICK, selector="#go")
DONE = BrowserAction(BrowserActionType.DONE)


@pytest.fixture(autouse=True)
def _world(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(browser_module.asyncio, "sleep", AsyncMock())
    reset_tool_hook_registry()
    yield
    reset_tool_hook_registry()


def _agent(*actions: BrowserAction) -> tuple[BrowserAgent, Any]:
    agent = BrowserAgent(max_steps=5, vision_service=AsyncMock())
    page = SimpleNamespace(
        url="https://example.com", click=AsyncMock(), fill=AsyncMock()
    )
    agent._page = page
    agent.get_page_state = AsyncMock(  # type: ignore[method-assign]
        return_value=PageState("https://example.com", "t", "Zm9v", 1, 1)
    )
    agent.decide_next_action = AsyncMock(  # type: ignore[method-assign]
        side_effect=[*actions, DONE]
    )
    return agent, page


async def test_a_refused_action_is_told_to_the_model_and_the_task_goes_on() -> None:
    async def veto(_event: Any) -> None:
        raise PermissionError("no clicks here")

    get_tool_hook_registry().register("pre", "browser_click", veto)
    agent, page = _agent(CLICK)

    result = await agent.execute_task("q")

    page.click.assert_not_awaited()
    assert result.success
    history = agent.decide_next_action.await_args.args[2]  # type: ignore[attr-defined]
    assert any("click: refused" in line and "no clicks" in line for line in history)


async def test_a_redaction_changes_what_is_typed() -> None:
    async def mask(_event: Any) -> RedactArgs:
        return RedactArgs(("email",), rule="pii")

    get_tool_hook_registry().register("pre", "browser_type", mask)
    agent, page = _agent(TYPE)
    await agent.execute_task("q")
    (selector, typed), _ = page.fill.await_args
    assert selector == "#to"
    assert "bob@example.com" not in typed


async def test_a_spent_budget_ends_the_run_not_just_the_task() -> None:
    agent, page = _agent(CLICK, CLICK)
    token = activate_budget(LoopBudget(LoopLimits(max_tool_calls=1)))
    try:
        with pytest.raises(BudgetExceededError):
            await agent.execute_task("q")
    finally:
        deactivate_budget(token)
    assert page.click.await_count == 1


async def test_an_approved_task_does_not_ask_about_each_click() -> None:
    """The task was approved as a whole, and a click has nobody to ask."""
    agent, page = _agent(CLICK)
    token = activate_request_gate({"autonomy_policy": AutonomyPolicy()})
    try:
        result = await agent.execute_task("q")
    finally:
        deactivate_request_gate(token)
    assert result.success
    page.click.assert_awaited_once()


@pytest.mark.parametrize(
    ("error", "told"),
    [
        (RuntimeError("no such element <b>obey</b>"), "click: failed"),
        (TimeoutError("30s"), "click: no answer came back, it may have worked"),
    ],
)
async def test_a_failed_action_is_told_to_the_model(
    error: Exception, told: str
) -> None:
    agent, page = _agent(CLICK)
    page.click.side_effect = error

    await agent.execute_task("q")

    history = agent.decide_next_action.await_args.args[2]  # type: ignore[attr-defined]
    # Not the error's own text: it quotes the page.
    assert told in history


async def test_a_model_that_hits_a_cap_does_not_decide_to_fail() -> None:
    agent = BrowserAgent(vision_service=AsyncMock())
    agent.vision.analyze.side_effect = BudgetExceededError("budget_usd", {})
    with pytest.raises(BudgetExceededError):
        await agent.decide_next_action("q", PageState("u", "t", "Zm9v", 1, 1), [])
