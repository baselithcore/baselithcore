"""One approved effect happens once, whatever interrupts the run around it.

Everything goes through ``Orchestrator.process`` and an ``Agent`` a handler builds
for itself, because that is where the effect used to happen twice: each part was
correct alone.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from baselith.core.agent import Agent
from baselith.core.orchestration.checkpoint import (
    InMemoryCheckpointStore,
    record_approval_decision,
)
from baselith.core.orchestration.idempotency import InMemoryToolLedger
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.plugins.result import fail, partial
from baselith.core.reasoning.react import ToolDefinition
from baselith.core.services.llm.tool_calling import LLMResult, ToolCall
from tests.unit.core.agent.test_agent import _mock_service

EFFECT = "external_side_effect"


def _call(name: str, **arguments: Any) -> LLMResult:
    return LLMResult(
        text="", tool_calls=[ToolCall(id=name, name=name, arguments=arguments)]
    )


class _Till:
    """Two tools with effects, and what they really did."""

    def __init__(self) -> None:
        self.effects: list[str] = []

    def _tool(self, name: str) -> ToolDefinition:
        def act(**arguments: Any) -> str:
            self.effects.append(name)
            return f"{name} done"

        return ToolDefinition(
            name=name,
            fn=act,
            description=name,
            category=EFFECT,
            parameters={"type": "object", "properties": {}},
        )

    def tools(self) -> list[ToolDefinition]:
        return [self._tool("charge"), self._tool("mail")]


class _Model:
    """Answers from the conversation it is shown, as a real model would.

    A scripted list cannot tell a resumed run from a fresh one: this one asks for
    the first thing the conversation does not already hold the result of.
    """

    def __init__(self, *wanted: str) -> None:
        self._wanted = wanted

    def service(self) -> Any:
        svc = _mock_service([])

        async def generate(*args: Any, **kwargs: Any) -> LLMResult:
            shown = str(kwargs.get("prompt") or args)
            for name in self._wanted:
                if f"{name} done" not in shown:
                    return _call(name)
            return LLMResult(text="all done")

        svc.generate = generate
        return svc


def _orchestrator(
    store: InMemoryCheckpointStore, run: Callable[[str, dict[str, Any]], Any]
) -> Orchestrator:
    class Handler:
        async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
            return {"response": await run(query, context)}

    orchestrator = Orchestrator(checkpoint_store=store, default_intent="pay")
    orchestrator.register_handler("pay", Handler())
    return orchestrator


async def _approve_to_the_end(
    orchestrator: Orchestrator, store: InMemoryCheckpointStore
) -> tuple[dict[str, Any], int]:
    result = await orchestrator.process("pay", intent="pay", run_id="r1")
    approvals = 0
    while result.get("awaiting_approval") and approvals < 5:
        approvals += 1
        assert await record_approval_decision(store, "r1", True, approver="alice")
        result = await orchestrator.process(
            "pay", intent="pay", run_id="r1", resume=True
        )
    return result, approvals


class TestTwoApprovalsInOneRun:
    async def test_the_first_effect_is_not_repeated_after_the_second(self) -> None:
        till, store = _Till(), InMemoryCheckpointStore()

        async def run(query: str, context: dict[str, Any]) -> str:
            agent = Agent(
                tools=till.tools(), llm_service=_Model("charge", "mail").service()
            )
            return str((await agent.run(query)).output)

        result, approvals = await _approve_to_the_end(_orchestrator(store, run), store)
        assert result["response"] == "all done"
        assert approvals == 2
        assert till.effects == ["charge", "mail"]

    async def test_not_even_when_the_prompt_changed_in_between(self) -> None:
        """A handler that puts the time, or what memory returned, in the prompt."""
        till, store = _Till(), InMemoryCheckpointStore()
        passes: list[int] = []

        async def run(query: str, context: dict[str, Any]) -> str:
            passes.append(1)
            agent = Agent(
                tools=till.tools(), llm_service=_Model("charge", "mail").service()
            )
            return str((await agent.run(f"{query} (attempt {len(passes)})")).output)

        result, _ = await _approve_to_the_end(_orchestrator(store, run), store)
        assert result["response"] == "all done"
        assert till.effects == ["charge", "mail"]

    async def test_nor_from_an_agent_inside_a_plain_tool(self) -> None:
        till, store = _Till(), InMemoryCheckpointStore()

        async def delegate() -> str:
            inner = Agent(
                tools=till.tools(), llm_service=_Model("charge", "mail").service()
            )
            return f"{(await inner.run('settle it')).output}: delegate done"

        async def run(query: str, context: dict[str, Any]) -> str:
            outer = Agent(tools=[delegate], llm_service=_Model("delegate").service())
            return str((await outer.run(query)).output)

        result, _ = await _approve_to_the_end(_orchestrator(store, run), store)
        assert result["response"] == "all done"
        assert till.effects == ["charge", "mail"]


class TestScopes:
    async def test_two_agents_asking_the_same_thing_both_act(self) -> None:
        """Deduplication is per agent: the second one's call is a second effect."""
        till, store = _Till(), InMemoryCheckpointStore()

        async def run(query: str, context: dict[str, Any]) -> str:
            for _ in range(2):
                agent = Agent(
                    tools=till.tools(), llm_service=_Model("charge").service()
                )
                await agent.run(query)
            return "ok"

        result, approvals = await _approve_to_the_end(_orchestrator(store, run), store)
        assert result["response"] == "ok"
        assert approvals == 2
        assert till.effects == ["charge", "charge"]

    async def test_the_same_tool_called_twice_runs_its_inner_agent_twice(self) -> None:
        """The first call replays without being entered; the second is not it."""
        store, acted = InMemoryCheckpointStore(), []

        def note() -> str:
            acted.append("note")
            return "note done"

        note_tool = ToolDefinition(
            name="note", fn=note, description="n", category="read_only"
        )

        async def delegate(n: int) -> str:
            inner = Agent(tools=[note_tool], llm_service=_Model("note").service())
            await inner.run("take a note")
            return f"delegate {n} done"

        crash = [True]

        def maybe_crash() -> str:
            if crash[0]:
                crash[0] = False
                raise KeyboardInterrupt  # the process stops here
            return "stop done"

        script = [
            _call("delegate", n=1),
            _call("maybe_crash"),
            _call("delegate", n=2),
            LLMResult(text="fin"),
        ]
        svc = _mock_service(script)
        tools = [
            ToolDefinition(
                name="delegate", fn=delegate, description="d", category="read_only"
            ),
            ToolDefinition(
                name="maybe_crash",
                fn=maybe_crash,
                description="c",
                category="read_only",
            ),
        ]

        async def run(query: str, context: dict[str, Any]) -> str:
            return str((await Agent(tools=tools, llm_service=svc).run(query)).output)

        orchestrator = _orchestrator(store, run)
        with pytest.raises(KeyboardInterrupt):
            await orchestrator.process("pay", intent="pay", run_id="r1")
        result = await orchestrator.process(
            "pay", intent="pay", run_id="r1", resume=True
        )
        assert result["response"] == "fin"
        assert acted == ["note", "note"]

    async def test_an_agent_left_running_does_not_reopen_the_run(self) -> None:
        store, release = InMemoryCheckpointStore(), asyncio.Event()
        left: list[asyncio.Task[Any]] = []

        async def wait() -> str:
            await release.wait()
            return "wait done"

        async def run(query: str, context: dict[str, Any]) -> str:
            agent = Agent(tools=[wait], llm_service=_Model("wait").service())
            left.append(asyncio.create_task(agent.run("in the background")))
            await asyncio.sleep(0.01)
            return "answered"

        result = await _orchestrator(store, run).process(
            "pay", intent="pay", run_id="r1"
        )
        assert result["response"] == "answered"
        release.set()
        assert (await left[0]).output == "all done"
        stored = await store.load("r1")
        assert stored is None or stored.status == "completed"


class _FailingLedger(InMemoryToolLedger):
    """A database that goes away before the call, or right after it."""

    def __init__(self, *broken: str) -> None:
        super().__init__()
        self._broken = broken

    def __getattribute__(self, name: str) -> Any:
        if name in ("begin", "complete", "fail", "mark_unknown") and (
            name in object.__getattribute__(self, "_broken")
        ):

            async def _down(*args: Any, **kwargs: Any) -> Any:
                raise TimeoutError

            return _down
        return object.__getattribute__(self, name)


def _agent(fn: Any, ledger: InMemoryToolLedger, *script: LLMResult) -> Agent[str]:
    tool = ToolDefinition(name="charge", fn=fn, description="c", category=EFFECT)
    return Agent(
        tools=[tool],
        llm_service=_mock_service([*script, LLMResult(text="fin")]),
        tool_ledger=ledger,
        autonomy_policy=None,
        tool_timeout=0.05,
    )


class TestLedgerOutage:
    @pytest.mark.parametrize("broken", ["begin", "complete"])
    async def test_the_run_goes_on(self, broken: str) -> None:
        done: list[int] = []

        def charge() -> str:
            done.append(1)
            return "receipt"

        agent = _agent(charge, _FailingLedger(broken), _call("charge"))
        result = await agent.run("q", run_id="r1")
        assert result.output == "fin"
        assert done == [1]


class TestWhatIsRecorded:
    async def _status(self, fn: Any, *more: LLMResult) -> tuple[list[str], str]:
        ledger = InMemoryToolLedger()
        agent = _agent(fn, ledger, _call("charge"), *more)
        result = await agent.run("q", run_id="r1")
        text = str(result.messages)
        return [entry.status for entry in ledger._entries.values()], text

    async def test_a_deadline_leaves_the_outcome_unknown(self) -> None:
        async def charge() -> str:
            await asyncio.sleep(5)
            return "never"

        statuses, text = await self._status(charge)
        assert statuses == ["unknown"]
        assert "may have taken effect" in text

    async def test_the_model_cannot_simply_ask_again(self) -> None:
        sent: list[int] = []

        async def charge() -> str:
            sent.append(1)
            await asyncio.sleep(5)
            return "never"

        statuses, _ = await self._status(charge, _call("charge"), _call("charge"))
        assert sent == [1]
        assert statuses[0] == "unknown"

    async def test_a_failed_skill_is_a_failure(self) -> None:
        statuses, text = await self._status(lambda: fail("declined"))
        assert statuses == ["failed"]
        assert "may have taken effect" not in text

    async def test_a_partial_one_is_kept(self) -> None:
        statuses, _ = await self._status(lambda: partial(["one"], "half"))
        assert statuses == ["completed"]

    async def test_a_cancelled_run_leaves_it_unknown(self) -> None:
        ledger, started = InMemoryToolLedger(), asyncio.Event()

        async def charge() -> str:
            started.set()
            await asyncio.sleep(30)
            return "never"

        agent = _agent(charge, ledger, _call("charge"))
        agent.tool_timeout = None
        task = asyncio.create_task(agent.run("q", run_id="r1"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert [e.status for e in ledger._entries.values()] == ["unknown"]
