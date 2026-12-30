"""The reasoning flow answers with ``response``, written from the winning path.

The orchestrator reads a flow handler's answer from ``response``. The handler
returned only ``content``, so every reasoning turn reached the person empty. The
search ends on a thought (one sentence of plan), so the answer is written from the
path that led to it, the way the core ``complex_reasoning`` handler does.
"""

from __future__ import annotations

import sys
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import baselith.core.config.reasoning as reasoning_config
import baselith.plugins.reasoning_agent.plugin  # noqa: F401
from baselith.core.config.reasoning import ReasoningConfig
from baselith.core.orchestration.checkpoint import Checkpoint, CheckpointManager
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.orchestration.limits import BudgetExceededError

# Resolve through sys.modules: a shim can clobber the package attribute.
_plugin = sys.modules["baselith.plugins.reasoning_agent.plugin"]

QUESTION = "Compare a B-tree and a BRIN index for a 50-million-row table."
PATH = [QUESTION, "Check how rows are ordered on disk.", "Pick BRIN if append-only."]
RESULT = {"best_solution": PATH[-1], "steps": PATH, "tree_visualization": "graph TD"}


def _handler(reply: Any, result: dict[str, Any] | None = None) -> tuple[Any, AsyncMock]:
    agent = MagicMock()
    agent.solve = AsyncMock(return_value=RESULT if result is None else result)
    generate = (
        AsyncMock(side_effect=reply)
        if isinstance(reply, BaseException)
        else AsyncMock(return_value=reply)
    )
    agent.llm_service.generate_response = generate
    return _plugin.ReasoningFlowHandler(agent), generate


async def test_the_answer_is_written_from_the_path_and_returned_as_response() -> None:
    handler, generate = _handler("Pick BRIN: the rows arrive in order.")
    result = await handler.handle(QUESTION, {})

    assert result["response"] == "Pick BRIN: the rows arrive in order."
    assert result["content"] == result["response"]  # older callers read this key
    assert result["metadata"]["steps"] == PATH
    assert result["metadata"]["tree_visualization"] == "graph TD"
    assert result["metadata"]["answer"] == "synthesized"
    prompt = generate.await_args.args[0]
    assert QUESTION in prompt and "Pick BRIN if append-only." in prompt


@pytest.mark.parametrize("failure", [RuntimeError("provider down"), TimeoutError(), ""])
async def test_a_failed_or_empty_call_leaves_the_numbered_path(failure) -> None:
    handler, _ = _handler(failure)
    result = await handler.handle(QUESTION, {})

    assert result["response"] == (
        "1. Check how rows are ordered on disk.\n2. Pick BRIN if append-only."
    )
    assert result["metadata"]["answer"] == "path"


async def test_a_search_that_found_nothing_still_says_so() -> None:
    handler, generate = _handler("never used", {"steps": []})
    result = await handler.handle(QUESTION, {})

    assert result["response"] == "No solution found."
    generate.assert_not_awaited()


async def test_the_operator_switch_returns_the_winning_thought(monkeypatch) -> None:
    config = ReasoningConfig(answer_synthesis=False)
    monkeypatch.setattr(reasoning_config, "get_reasoning_config", lambda: config)
    handler, generate = _handler("never used")
    result = await handler.handle(QUESTION, {})

    assert result["response"] == PATH[-1]
    assert result["metadata"]["answer"] == "thought"
    generate.assert_not_awaited()


async def test_the_runs_own_budget_is_not_swallowed() -> None:
    handler, _ = _handler(BudgetExceededError("max_tokens", MagicMock()))
    with pytest.raises(BudgetExceededError):
        await handler.handle(QUESTION, {})


async def test_a_resumed_run_replays_the_answer_it_already_paid_for() -> None:
    store = InMemoryCheckpointStore()
    handler, generate = _handler("Pick BRIN.")
    checkpoint = Checkpoint(run_id="r1")
    await store.save(checkpoint)
    manager = CheckpointManager(store, checkpoint)
    await handler.handle(QUESTION, {"checkpoint": manager})
    assert generate.await_count == 1

    loaded = await store.load("r1")
    assert loaded is not None
    resumed = CheckpointManager(store, loaded)
    again, generate_again = _handler(AssertionError("answered twice"))
    result = await again.handle(QUESTION, {"checkpoint": resumed})
    assert result["response"] == "Pick BRIN."
    generate_again.assert_not_awaited()
