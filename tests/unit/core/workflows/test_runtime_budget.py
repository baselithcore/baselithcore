"""A catalog run is charged against a per-run loop budget.

Before, ``WorkflowRuntime`` bound no budget, so an API/trigger/cron/MCP run had
``max_steps`` and a timeout but no dollar or token cap on its LLM nodes. Now a
standalone run binds its own, and a run nested in an orchestrated request
charges the request's budget instead of opening a second one.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from baselith.core.config.workflows import WorkflowsConfig
from baselith.core.orchestration.budget_context import (
    activate_budget,
    charge_llm_cost,
    deactivate_budget,
    get_active_budget,
)
from baselith.core.orchestration.checkpoint import InMemoryCheckpointStore
from baselith.core.orchestration.limits import LoopBudget, LoopLimits
from baselith.core.workflows.builder import WorkflowBuilder
from baselith.core.workflows.catalog import WorkflowCatalog
from baselith.core.workflows.executor import WorkflowExecutor
from baselith.core.workflows.runtime import COMPLETED, FAILED, WorkflowRuntime

pytestmark = [pytest.mark.unit]

#: A priced model, so the charge is in dollars as well as tokens.
MODEL = "gpt-4o"


class ChargingLLM:
    """Stands in for ``LLMService``: charges the ambient budget like the real one."""

    def __init__(self) -> None:
        self.budgets: list[LoopBudget | None] = []

    async def generate_response(self, prompt: str, **_: Any) -> str:
        self.budgets.append(get_active_budget())
        charge_llm_cost(MODEL, 1_000, 500)
        return f"echo {prompt}"


def _runtime(llm: ChargingLLM, store: Any = None) -> WorkflowRuntime:
    wf = WorkflowBuilder("b").start().llm("ask", "say {{ input }}").end().build()
    wf.id = "ask"
    catalog = WorkflowCatalog()
    catalog.register(wf)
    return WorkflowRuntime(
        catalog,
        config=WorkflowsConfig(WORKFLOWS_ENABLED="true"),
        executor_factory=lambda: WorkflowExecutor(services={"llm": llm}),
        checkpoint_store=store,
    )


async def test_a_standalone_run_charges_its_llm_node_to_a_bound_budget() -> None:
    llm = ChargingLLM()
    assert get_active_budget() is None

    record = await _runtime(llm).run("ask", "hi")

    assert record.status == COMPLETED
    (budget,) = llm.budgets
    assert budget is not None
    assert budget.tokens == 1_500 and budget.cost_usd > 0
    # The binding is scoped to the run.
    assert get_active_budget() is None


async def test_a_run_inside_an_orchestrated_request_reuses_its_budget() -> None:
    llm = ChargingLLM()
    parent = LoopBudget(limits=LoopLimits())
    token = activate_budget(parent)
    try:
        record = await _runtime(llm).run("ask", "hi")
        assert get_active_budget() is parent
    finally:
        deactivate_budget(token)

    assert record.status == COMPLETED
    assert llm.budgets == [parent]
    assert parent.tokens == 1_500


async def test_the_budget_cap_fails_the_run() -> None:
    llm = ChargingLLM()
    parent = LoopBudget(limits=LoopLimits(budget_usd=1e-9))
    token = activate_budget(parent)
    try:
        record = await _runtime(llm).run("ask", "hi")
    finally:
        deactivate_budget(token)

    assert record.status == FAILED
    assert "budget" in (record.error or "").lower()


async def test_a_background_run_is_bound_too() -> None:
    llm = ChargingLLM()
    runtime = _runtime(llm)
    record = runtime.submit("ask", "hi")
    for _ in range(100):
        if record.status != "running":
            break
        await asyncio.sleep(0.01)
    assert record.status == COMPLETED
    assert llm.budgets and llm.budgets[0] is not None


async def test_a_checkpointed_run_saves_its_own_budget_counters() -> None:
    """The run's own budget rides on the checkpoint, so a resume continues it."""
    from baselith.core.workflows.runtime import INTENT_PREFIX

    store = InMemoryCheckpointStore()
    llm = ChargingLLM()
    wf = (
        WorkflowBuilder("g")
        .start()
        .llm("ask", "say {{ input }}")
        .human("gate")
        .end()
        .build()
    )
    wf.id = "gated"
    catalog = WorkflowCatalog()
    catalog.register(wf)
    runtime = WorkflowRuntime(
        catalog,
        config=WorkflowsConfig(WORKFLOWS_ENABLED="true"),
        executor_factory=lambda: WorkflowExecutor(services={"llm": llm}),
        checkpoint_store=store,
    )

    record = await runtime.run("gated", "hi")

    checkpoint = await store.load(record.run_id)
    assert checkpoint is not None and checkpoint.intent == f"{INTENT_PREFIX}gated"
    assert checkpoint.budget.get("tokens") == 1_500
