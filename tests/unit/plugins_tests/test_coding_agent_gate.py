"""Every sandbox run of a coding task passes the gate of ``execute_code``."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from baselith.core.orchestration.budget_context import (
    activate_budget,
    activate_request_gate,
    deactivate_budget,
    deactivate_request_gate,
)
from baselith.core.orchestration.checkpoint import Checkpoint, CheckpointManager
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.orchestration.checkpoint_scope import bind_checkpoint
from baselith.core.orchestration.contract import (
    AgentContract,
    Capabilities,
    ContractValidator,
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
from baselith.plugins.coding_agent import CodingAgent, Workspace
from baselith.plugins.coding_agent import tools as tools_module

from .coding_agent_fakes import ADD_TESTS, BAD_ADD, GOOD_ADD, LocalSandbox, ScriptedLLM

pytestmark = [pytest.mark.unit]

WS = Workspace({"pkg/mod.py": BAD_ADD}, "pkg/mod.py", "tests/test_fix.py")
WS_TESTS = ADD_TESTS.replace("from solution", "from pkg.mod")


@pytest.fixture(autouse=True)
def _hooks() -> Iterator[None]:
    reset_tool_hook_registry()
    yield
    reset_tool_hook_registry()


def _answer(tests: str = ADD_TESTS, code: str = GOOD_ADD) -> dict[str, Any]:
    return {"code": code, "tests": tests, "explanation": "x", "changes": ["c"]}


def _agent(answers: list[Any], attempts: int = 1) -> tuple[CodingAgent, LocalSandbox]:
    agent = CodingAgent(max_fix_attempts=attempts, execution_timeout=60)
    sandbox = LocalSandbox()
    agent._llm, agent._sandbox = ScriptedLLM(answers), sandbox
    return agent, sandbox


def _veto() -> list[Any]:
    seen: list[Any] = []

    async def veto(event: Any) -> None:
        seen.append(event)
        raise PermissionError("no code runs here")

    get_tool_hook_registry().register("pre", "execute_code", veto)
    return seen


async def test_a_veto_stops_every_attempt_of_a_fix() -> None:
    seen = _veto()
    agent, sandbox = _agent([_answer(), _answer()], attempts=2)

    result = await agent.fix_code(BAD_ADD, "wrong sum")

    assert sandbox.calls == 0
    assert not result.success
    assert "no code runs here" in (result.error or "")
    assert len(seen) >= 2, "each attempt is asked about"


async def test_a_veto_stops_a_workspace_run_before_anything_is_staged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    staged: list[Any] = []
    monkeypatch.setattr(
        "baselith.plugins.coding_agent.workspace.agent.stage", staged.append
    )
    _veto()
    agent, sandbox = _agent([_answer(WS_TESTS)])

    result = await agent.fix_in_workspace(WS, "add(2, 3) returns -1")

    assert (sandbox.calls, staged) == (0, [])
    assert not result.verified


async def test_the_contract_of_the_request_covers_the_runs() -> None:
    contract = AgentContract(
        name="c",
        version="1.0.0",
        identity="fixes",
        capabilities=Capabilities(allowed_tools=["fix_code"]),
    )
    agent, sandbox = _agent([_answer()])
    token = activate_request_gate({"contract_validator": ContractValidator(contract)})
    try:
        result = await agent.fix_code(BAD_ADD, "wrong sum")
    finally:
        deactivate_request_gate(token)
    assert sandbox.calls == 0
    assert "execute_code" in (result.error or "")


async def test_a_hook_sees_the_code_and_what_it_masks_is_what_runs() -> None:
    async def mask(_event: Any) -> RedactArgs:
        return RedactArgs(("email",), rule="pii")

    get_tool_hook_registry().register("pre", "execute_code", mask)
    scripts: list[str] = []

    class Recording(LocalSandbox):
        async def execute_code_async(self, code: str, *a: Any, **k: Any) -> Any:
            scripts.append(code)
            return await super().execute_code_async(code, *a, **k)

    code = GOOD_ADD + 'OWNER = "bob@example.com"\n'
    agent, _ = _agent([_answer(code=code)])
    agent._sandbox = Recording()
    await agent.fix_code(BAD_ADD, "wrong sum")
    assert scripts
    assert "bob@example.com" not in "".join(scripts)


@pytest.mark.parametrize("through_tool", [False, True])
async def test_a_spent_budget_ends_the_run_and_is_not_an_attempt(
    through_tool: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, sandbox = _agent([_answer(code=BAD_ADD), _answer()], attempts=5)
    monkeypatch.setattr(tools_module, "CodingAgent", lambda: agent)
    (tool,) = [
        t
        for t in tools_module.build_coding_tool_definitions()
        if t["name"] == "fix_code"
    ]
    fix = tool["handler"] if through_tool else agent.fix_code
    token = activate_budget(LoopBudget(LoopLimits(max_tool_calls=1)))
    try:
        with pytest.raises(BudgetExceededError):
            await fix(BAD_ADD, "wrong sum")
    finally:
        deactivate_budget(token)
    assert sandbox.calls == 1


async def test_a_resumed_run_asks_again_for_a_run_that_was_refused() -> None:
    store = InMemoryCheckpointStore()
    checkpoint = Checkpoint(run_id="run-1")
    await store.save(checkpoint)
    _veto()
    agent, sandbox = _agent([_answer()])
    with bind_checkpoint(CheckpointManager(store, checkpoint)):
        refused = await agent.fix_code(BAD_ADD, "wrong sum")
    assert (refused.success, sandbox.calls) == (False, 0)

    reset_tool_hook_registry()
    loaded = await store.load("run-1")
    assert loaded is not None
    agent, sandbox = _agent([])
    with bind_checkpoint(CheckpointManager(store, loaded)):
        result = await agent.fix_code(BAD_ADD, "wrong sum")
    assert result.success
    assert sandbox.calls > 0
