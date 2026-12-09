"""Blocking tool and sandbox work has pools of its own.

A synchronous tool, a workflow TOOL node and a sandbox wait all blocked a
thread of the interpreter's default pool, the one DNS resolution and the audit
appends also use. Eight agents each running eight one-second tools therefore
held every thread for five seconds and an unrelated ``to_thread`` waited 3.8 s.
Each kind of blocking work now runs on a dedicated, bounded pool, and the
caller's context (tenant, principal) is carried across the thread hop
explicitly, because ``run_in_executor`` does not copy it the way
``to_thread`` does.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from baselith.core.auth.principal import AgentPrincipal, acting_as, current_principal
from baselith.core.context import (
    get_tenant_or_default,
    reset_tenant_context,
    set_tenant_context,
)
from baselith.core.utils import concurrency
from baselith.core.utils.concurrency import (
    get_sandbox_executor,
    get_tool_executor,
    run_sandbox_call,
    run_tool_call,
    shutdown_tool_executors,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fresh_pools():
    shutdown_tool_executors(wait=True)
    yield
    shutdown_tool_executors(wait=True)


async def test_a_tool_call_runs_off_the_loop_on_its_own_pool() -> None:
    names: list[str] = []
    await asyncio.to_thread(lambda: names.append(threading.current_thread().name))

    ran_on = await run_tool_call(lambda: threading.current_thread().name)

    assert ran_on.startswith("baselith-tool")
    assert ran_on not in names
    assert threading.current_thread().name != ran_on


async def test_a_sandbox_call_runs_on_a_pool_of_its_own() -> None:
    tool = await run_tool_call(lambda: threading.current_thread().name)
    sandbox = await run_sandbox_call(lambda: threading.current_thread().name)

    assert sandbox.startswith("baselith-sandbox")
    assert get_tool_executor() is not get_sandbox_executor()
    assert not tool.startswith("baselith-sandbox")


async def test_arguments_and_results_cross_the_hop() -> None:
    def add(a: int, b: int, *, c: int) -> int:
        return a + b + c

    assert await run_tool_call(add, 1, 2, c=3) == 6
    assert await run_sandbox_call(add, 1, 2, c=3) == 6


async def test_an_exception_reaches_the_caller() -> None:
    def boom() -> None:
        raise ValueError("nope")

    with pytest.raises(ValueError, match="nope"):
        await run_tool_call(boom)


async def test_tenant_and_principal_survive_the_thread_hop() -> None:
    principal = AgentPrincipal(user_id="u-7", client_id="client-1")
    token = set_tenant_context("tenant-a")
    try:
        with acting_as(principal):
            seen = await run_tool_call(
                lambda: (get_tenant_or_default(), current_principal())
            )
            seen_sandbox = await run_sandbox_call(
                lambda: (get_tenant_or_default(), current_principal())
            )
    finally:
        reset_tenant_context(token)

    assert seen == ("tenant-a", principal)
    assert seen_sandbox == ("tenant-a", principal)


async def test_what_the_tool_binds_does_not_leak_back() -> None:
    def rebinding() -> None:
        set_tenant_context("somebody-else")

    token = set_tenant_context("tenant-a")
    try:
        await run_tool_call(rebinding)
        assert get_tenant_or_default() == "tenant-a"
    finally:
        reset_tenant_context(token)


async def test_a_saturated_tool_pool_does_not_delay_the_default_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(concurrency, "_configured_tool_threads", lambda: 2)
    release = threading.Event()

    def hold() -> None:
        release.wait(5)

    blockers = [asyncio.ensure_future(run_tool_call(hold)) for _ in range(6)]
    await asyncio.sleep(0.05)  # the pool is full and four calls are queued
    started = time.perf_counter()
    await asyncio.to_thread(lambda: None)
    waited = time.perf_counter() - started
    release.set()
    await asyncio.gather(*blockers)

    assert waited < 0.2


async def test_a_saturated_sandbox_pool_does_not_delay_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(concurrency, "_configured_tool_threads", lambda: 1)
    release = threading.Event()
    held = asyncio.ensure_future(run_sandbox_call(lambda: release.wait(5)))
    await asyncio.sleep(0.05)

    started = time.perf_counter()
    await run_tool_call(lambda: None)
    waited = time.perf_counter() - started
    release.set()
    await held

    assert waited < 0.2


def test_the_pool_is_bounded_by_the_configured_width(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(concurrency, "_configured_tool_threads", lambda: 3)
    assert get_tool_executor()._max_workers == 3
    assert get_sandbox_executor()._max_workers == 3


def test_unset_the_pool_is_as_wide_as_the_default_executor() -> None:
    expected = min(32, (concurrency.os.cpu_count() or 1) + 4)
    assert concurrency._configured_tool_threads() == expected


def test_the_width_comes_from_the_orchestration_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORCHESTRATOR_TOOL_THREADS", "5")
    from baselith.core.config import orchestration

    monkeypatch.setattr(orchestration, "_orchestration_config", None, raising=False)
    monkeypatch.setattr(
        orchestration,
        "get_orchestration_config",
        lambda: orchestration.OrchestrationConfig(),
    )
    assert concurrency._configured_tool_threads() == 5


def test_a_broken_config_layer_falls_back_to_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from baselith.core.config import orchestration

    def broken() -> None:
        raise RuntimeError("config unavailable")

    monkeypatch.setattr(orchestration, "get_orchestration_config", broken)
    assert concurrency._configured_tool_threads() >= 1
