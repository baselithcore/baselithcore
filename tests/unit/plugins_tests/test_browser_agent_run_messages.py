"""The browser loop takes in what its user adds while it browses."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from baselith.core.orchestration.checkpoint import (
    Checkpoint,
    CheckpointManager,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_scope import bind_checkpoint
from baselith.core.orchestration.run_inbox import new_entry
from baselith.plugins.browser_agent.agent import BrowserAgent
from baselith.plugins.browser_agent.types import (
    BrowserAction,
    BrowserActionType,
    PageState,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(("max_steps", "steps"), [(5, 2), (1, 1)])
async def test_done_waits_for_an_unread_message(max_steps: int, steps: int) -> None:
    store, run = InMemoryCheckpointStore(), Checkpoint(run_id="r")
    await store.save(run)
    manager = CheckpointManager(store, run)
    agent = BrowserAgent(max_steps=max_steps)
    agent._page = object()
    page = PageState("https://example.com", "t", "Zm9v", 1280, 720, "")
    agent.get_page_state = AsyncMock(return_value=page)  # type: ignore[method-assign]
    tasks: list[str] = []

    async def decide(task: str, *_: Any) -> BrowserAction:
        tasks.append(task)
        if len(tasks) == 1:
            await manager.add_user_message(new_entry("m1", "only in stock"))
        return BrowserAction(action_type=BrowserActionType.DONE, reasoning="done")

    agent.decide_next_action = decide  # type: ignore[method-assign]
    with bind_checkpoint(manager):
        result = await agent.execute_task("find a lamp")
    assert result.success and result.steps_taken == steps == len(tasks)
    assert tasks[0] == "find a lamp"
    assert ("only in stock" in tasks[-1]) is (steps == 2)
