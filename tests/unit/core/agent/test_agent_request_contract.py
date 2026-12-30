"""A typed ``Agent`` built inside a request answers to the request's contract.

A request that runs under a tool contract (an allow-list, a forbidden list)
says so for every agent run inside it. Before, a handler that built its own
``Agent`` got a gate context with no contract in it, so the nested agent could
call a tool the request itself would have been refused.
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.agent import Agent
from baselith.core.services.llm.tool_calling import LLMResult
from tests.unit.core.agent.test_agent_messages import _call, _service
from tests.unit.core.agent.test_agent_request_gate import (
    FULL,
    _read,
    _Request,
    _run,
    _tool_result,
    _wipe,
)


def _contract(**capabilities: Any) -> Any:
    from baselith.core.orchestration.contract import (
        AgentContract,
        Capabilities,
        ContractValidator,
    )

    return ContractValidator(
        AgentContract(
            name="front-desk",
            version="1.0.0",
            identity="Answers questions.",
            capabilities=Capabilities(**capabilities),
        )
    )


@pytest.mark.asyncio
class TestNestedAgentAnswersToTheRequestContract:
    """Handing the work to a nested agent is not a way around the tool list."""

    async def test_a_tool_the_request_does_not_allow_is_refused(self) -> None:
        calls, wipe = _wipe()
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])
        context = {
            "autonomy_policy": FULL,
            "contract_validator": _contract(allowed_tools=["read"]),
        }

        with _Request(context):
            await _run(wipe, svc)

        assert calls == []
        assert _tool_result(svc).is_error is True

    async def test_a_tool_the_request_allows_runs(self) -> None:
        calls, read = _read()
        svc = _service([_call("read", {"target": "db"}), LLMResult(text="ok")])
        context = {
            "autonomy_policy": FULL,
            "contract_validator": _contract(allowed_tools=["read"]),
        }

        with _Request(context):
            await _run(read, svc)

        assert calls == ["db"]

    async def test_an_agent_with_its_own_policy_still_answers_to_it(self) -> None:
        calls, wipe = _wipe()
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])

        with _Request({"contract_validator": _contract(allowed_tools=["read"])}):
            await _run(wipe, svc, autonomy_policy=FULL)

        assert calls == []

    async def test_an_agent_with_its_own_contract_keeps_it(self) -> None:
        calls, wipe = _wipe()
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])
        agent = Agent(tools=[wipe], llm_service=svc, autonomy_policy=FULL)
        agent._contract_validator = _contract(allowed_tools=["wipe"])

        with _Request({"contract_validator": _contract(allowed_tools=["read"])}):
            await agent.run("q")

        assert calls == ["db"]

    async def test_no_contract_on_the_request_changes_nothing(self) -> None:
        calls, wipe = _wipe()
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])

        with _Request({"autonomy_policy": FULL}):
            await _run(wipe, svc)

        assert calls == ["db"]


def _nested(contract_on: str) -> tuple[list[str], Agent[Any]]:
    """A planner whose only tool is a worker that can ``wipe``.

    ``contract_on`` says which of the two carries a contract that allows the
    worker tool and nothing else.
    """
    from baselith.core.agent.as_tool import agent_tool

    calls, wipe = _wipe()
    inner = _service([_call("wipe", {"target": "db"}), LLMResult(text="inner done")])
    worker: Agent[Any] = Agent(tools=[wipe], llm_service=inner, autonomy_policy=FULL)
    wrapper = agent_tool(worker, name="worker", description="Does the work.")
    outer = _service([_call("worker", {"task": "clean up"}), LLMResult(text="ok")])
    planner: Agent[Any] = Agent(
        tools=[wrapper], llm_service=outer, autonomy_policy=FULL
    )
    if contract_on == "planner":
        planner._contract_validator = _contract(allowed_tools=["worker"])
    return calls, planner


@pytest.mark.asyncio
class TestAnAgentToolAnswersToItsParentsContract:
    async def test_a_standalone_parents_contract_reaches_the_agent_it_runs(
        self,
    ) -> None:
        calls, planner = _nested("planner")
        await planner.run("q")
        assert calls == []

    async def test_without_a_contract_the_nested_agent_runs_its_tool(self) -> None:
        calls, planner = _nested("nobody")
        await planner.run("q")
        assert calls == ["db"]

    async def test_a_parent_with_a_contract_and_no_policy_hands_it_down(self) -> None:
        calls, planner = _nested("planner")
        planner._autonomy_policy = None
        planner._guard_destructive = False
        await planner.run("q")
        assert calls == []

    async def test_inside_a_request_the_parents_own_contract_is_the_nearest(
        self,
    ) -> None:
        """The request allows ``wipe``; the planner's own contract does not."""
        calls, planner = _nested("planner")
        request = {
            "autonomy_policy": FULL,
            "contract_validator": _contract(allowed_tools=["worker", "wipe"]),
        }
        with _Request(request):
            await planner.run("q")
        assert calls == []

    async def test_inside_a_request_the_requests_contract_goes_all_the_way_down(
        self,
    ) -> None:
        calls, planner = _nested("nobody")
        request = {
            "autonomy_policy": FULL,
            "contract_validator": _contract(allowed_tools=["worker"]),
        }
        with _Request(request):
            await planner.run("q")
        assert calls == []
