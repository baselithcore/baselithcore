"""A TOOL node's blocking callable no longer blocks the event loop.

A synchronous callable ran inline on the loop: four 50 ms tools in a PARALLEL
node stalled every other request of the process for 224 ms. It now runs on the
tool pool, the way the typed agent's sync tools do, with the caller's tenant
and principal; a coroutine function is still awaited where it is.
"""

from __future__ import annotations

import asyncio
import functools
import threading
import time
from typing import Any

import pytest

from baselith.core.context import (
    get_tenant_or_default,
    reset_tenant_context,
    set_tenant_context,
)
from baselith.core.workflows.builder import WorkflowBuilder
from baselith.core.workflows.executor import ExecutionStatus, WorkflowExecutor

pytestmark = pytest.mark.unit


def _workflow(**tool_config: Any):
    return (
        WorkflowBuilder("off-loop")
        .start()
        .tool("t", tool_id="blk", **tool_config)
        .end()
        .build()
    )


async def test_a_sync_tool_runs_on_the_tool_pool_not_the_loop() -> None:
    seen: list[str] = []

    def blocking(value: Any) -> Any:
        seen.append(threading.current_thread().name)
        return f"{value}!"

    result = await WorkflowExecutor(tools={"blk": blocking}).execute(_workflow(), "x")

    assert result.status is ExecutionStatus.COMPLETED
    assert result.output == "x!"
    assert seen and seen[0].startswith("baselith-tool")


async def test_a_blocking_tool_does_not_stall_the_event_loop() -> None:
    def blocking(value: Any) -> Any:
        time.sleep(0.15)
        return value

    lags: list[float] = []

    async def ticker() -> None:
        while True:
            before = time.perf_counter()
            await asyncio.sleep(0.01)
            lags.append(time.perf_counter() - before - 0.01)

    task = asyncio.ensure_future(ticker())
    await asyncio.sleep(0.03)
    await WorkflowExecutor(tools={"blk": blocking}).execute(_workflow(), "x")
    task.cancel()

    assert max(lags) < 0.1  # inline, it stalled for the whole 0.15 s


async def test_the_tenant_travels_with_the_call() -> None:
    seen: list[str] = []

    def blocking(value: Any) -> Any:
        seen.append(get_tenant_or_default())
        return value

    token = set_tenant_context("tenant-5")
    try:
        await WorkflowExecutor(tools={"blk": blocking}).execute(_workflow(), "x")
    finally:
        reset_tenant_context(token)

    assert seen == ["tenant-5"]


async def test_a_coroutine_function_is_still_awaited_on_the_loop() -> None:
    seen: list[int] = []

    async def coroutine(value: Any) -> Any:
        seen.append(threading.get_ident())
        return value

    await WorkflowExecutor(tools={"blk": coroutine}).execute(_workflow(), "x")

    assert seen == [threading.get_ident()]


async def test_a_sync_callable_returning_an_awaitable_is_awaited() -> None:
    async def inner(prefix: str, value: Any) -> str:
        return f"{prefix}{value}"

    result = await WorkflowExecutor(
        tools={"blk": functools.partial(inner, ">")}
    ).execute(_workflow(), "x")

    assert result.output == ">x"


async def test_keyword_arguments_reach_a_sync_tool() -> None:
    def blocking(*, who: str) -> str:
        return f"hi {who}"

    workflow = (
        WorkflowBuilder("kw")
        .start()
        .tool("t", tool_id="blk", arguments={"who": "{{ input }}"})
        .end()
        .build()
    )
    result = await WorkflowExecutor(tools={"blk": blocking}).execute(workflow, "ada")

    assert result.output == "hi ada"


async def test_a_sync_tool_that_raises_fails_the_node() -> None:
    def blocking(value: Any) -> Any:
        raise ValueError("bad input")

    result = await WorkflowExecutor(tools={"blk": blocking}).execute(_workflow(), "x")

    assert result.status is ExecutionStatus.FAILED
    assert "bad input" in (result.error or "")
