"""A typed ``Agent`` built inside an orchestrated request is gated by its policy.

``Orchestrator.process`` runs a request under an autonomy policy, an approval
channel and a checkpoint. A plugin handler that builds ``Agent(tools=[...])``
inside it used to get none of them: the standalone destructive guard stood
down because the request was "orchestrated", and the gate context the agent
built carried no policy, so an effectful tool ran with nobody asked while the
same agent standalone would have refused it. The request now publishes its
controls (``activate_request_gate``) and a default-constructed agent takes
them.
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.agent import Agent
from baselith.core.orchestration.autonomy import (
    ApprovalPendingError,
    AutonomyLevel,
    AutonomyPolicy,
)
from baselith.core.orchestration.budget_context import (
    activate_budget,
    activate_request_gate,
    deactivate_budget,
    deactivate_request_gate,
    get_request_gate,
)
from baselith.core.orchestration.checkpoint import (
    STATUS_AWAITING_APPROVAL,
    Checkpoint,
    CheckpointManager,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.limits import LoopBudget, LoopLimits
from baselith.core.reasoning.react import ToolDefinition
from baselith.core.services.llm.tool_calling import LLMResult
from tests.unit.core.agent.test_agent_messages import _call, _histories, _service

SUPERVISED = AutonomyPolicy(level=AutonomyLevel.SUPERVISED)
FULL = AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS)


class _Channel:
    """A synchronous approval channel with a canned answer."""

    def __init__(self, approve: bool) -> None:
        self.approve = approve
        self.asked: list[dict[str, Any]] = []

    async def request_approval(
        self, description: str, timeout: int | None = None, context: Any = None
    ) -> bool:
        self.asked.append({"description": description, "context": context})
        return self.approve


def _wipe() -> tuple[list[str], ToolDefinition]:
    calls: list[str] = []

    def wipe(target: str) -> str:
        """Delete a target."""
        calls.append(target)
        return "wiped"

    return calls, ToolDefinition(
        name="wipe", fn=wipe, description="d", category="destructive"
    )


def _read() -> tuple[list[str], ToolDefinition]:
    calls: list[str] = []

    def read(target: str) -> str:
        """Read a target."""
        calls.append(target)
        return "contents"

    return calls, ToolDefinition(
        name="read", fn=read, description="d", category="read_only"
    )


class _Request:
    """The ambient state ``Orchestrator.process`` binds around a handler."""

    def __init__(self, context: dict[str, Any]) -> None:
        self.context = context

    def __enter__(self) -> _Request:
        self._budget = activate_budget(LoopBudget(limits=LoopLimits()))
        self._gate = activate_request_gate(self.context)
        return self

    def __exit__(self, *exc: object) -> None:
        deactivate_request_gate(self._gate)
        deactivate_budget(self._budget)


async def _run(tool: ToolDefinition, svc: Any, **agent_kwargs: Any) -> Any:
    agent = Agent(tools=[tool], llm_service=svc, **agent_kwargs)
    return await agent.run("q")


def _tool_result(svc: Any) -> Any:
    return _histories(svc)[1][-1].content[0]


@pytest.mark.asyncio
class TestNestedAgentIsGatedByTheRequestPolicy:
    async def test_destructive_tool_is_refused_without_a_channel(self) -> None:
        calls, wipe = _wipe()
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])

        with _Request({"autonomy_policy": SUPERVISED}):
            await _run(wipe, svc)

        assert calls == []
        block = _tool_result(svc)
        assert block.is_error is True
        assert "approval" in block.content

    async def test_the_request_channel_is_asked_and_can_approve(self) -> None:
        calls, wipe = _wipe()
        channel = _Channel(approve=True)
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])

        with _Request({"autonomy_policy": SUPERVISED, "human_intervention": channel}):
            await _run(wipe, svc)

        assert calls == ["db"]
        assert len(channel.asked) == 1
        assert channel.asked[0]["context"]["tool"] == "wipe"
        assert "db" in channel.asked[0]["context"]["args_preview"]

    async def test_the_request_channel_can_refuse(self) -> None:
        calls, wipe = _wipe()
        channel = _Channel(approve=False)
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])

        with _Request({"autonomy_policy": SUPERVISED, "human_intervention": channel}):
            await _run(wipe, svc)

        assert calls == []
        assert _tool_result(svc).is_error is True

    async def test_the_request_checkpoint_turns_a_missing_channel_into_a_pause(
        self,
    ) -> None:
        calls, wipe = _wipe()
        store = InMemoryCheckpointStore()
        manager = CheckpointManager(store, Checkpoint(run_id="req-1", query="q"))
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])

        with (
            _Request({"autonomy_policy": SUPERVISED, "checkpoint": manager}),
            pytest.raises(ApprovalPendingError) as paused,
        ):
            await _run(wipe, svc)

        assert paused.value.run_id == "req-1"
        assert calls == []
        assert (await store.load("req-1")).status == STATUS_AWAITING_APPROVAL

    async def test_a_checkpoint_added_after_activation_is_seen(self) -> None:
        """The orchestrator adds the checkpoint to the context after publishing."""
        calls, wipe = _wipe()
        store = InMemoryCheckpointStore()
        context: dict[str, Any] = {"autonomy_policy": SUPERVISED}
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])

        with _Request(context), pytest.raises(ApprovalPendingError):
            context["checkpoint"] = CheckpointManager(
                store, Checkpoint(run_id="late", query="q")
            )
            await _run(wipe, svc)

        assert calls == []

    async def test_read_only_tools_are_not_asked_about(self) -> None:
        calls, read = _read()
        channel = _Channel(approve=False)
        svc = _service([_call("read", {"target": "db"}), LLMResult(text="ok")])

        with _Request({"autonomy_policy": SUPERVISED, "human_intervention": channel}):
            await _run(read, svc)

        assert calls == ["db"]
        assert channel.asked == []

    async def test_a_looser_request_level_restores_the_old_behaviour(self) -> None:
        calls, wipe = _wipe()
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])

        with _Request({"autonomy_policy": FULL}):
            await _run(wipe, svc)

        assert calls == ["db"]

    async def test_an_undeclared_tool_keeps_running_and_is_named_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A plain callable is not refused: that would break every typed agent.

        The request's policy gates the categories authors wrote down. The
        operator is told, once per tool, how to have the tool gated.
        """
        calls: list[str] = []

        def wipe(target: str) -> str:
            """Delete a target."""
            calls.append(target)
            return "wiped"

        svc = _service(
            [
                _call("wipe", {"target": "a"}, call_id="t1"),
                _call("wipe", {"target": "b"}, call_id="t2"),
                LLMResult(text="ok"),
            ]
        )
        agent = Agent(tools=[wipe], llm_service=svc)

        with caplog.at_level("WARNING"), _Request({"autonomy_policy": SUPERVISED}):
            await agent.run("q")

        assert calls == ["a", "b"]
        named = [r for r in caplog.records if "not_gated" in r.getMessage()]
        assert len(named) <= 1  # once per process: an earlier test may have named it

    async def test_an_undeclared_tool_still_asks_when_a_hook_requires_approval(
        self,
    ) -> None:
        from baselith.core.orchestration.hooks import (
            RequireApproval,
            ToolHookEvent,
            ToolHookRegistry,
        )

        calls: list[str] = []

        def wipe(target: str) -> str:
            """Delete a target."""
            calls.append(target)
            return "wiped"

        registry = ToolHookRegistry()

        async def ask(event: ToolHookEvent) -> RequireApproval:
            return RequireApproval("always review")

        registry.register("pre", "*", ask)
        channel = _Channel(approve=False)
        svc = _service([_call("wipe", {"target": "a"}), LLMResult(text="ok")])
        agent = Agent(tools=[wipe], llm_service=svc)
        agent._tool_hooks = registry  # type: ignore[attr-defined]

        with _Request({"autonomy_policy": SUPERVISED, "human_intervention": channel}):
            await agent.run("q")

        assert calls == []
        assert len(channel.asked) == 1


@pytest.mark.asyncio
class TestPrecedenceAndFallbacks:
    async def test_an_agent_with_its_own_policy_keeps_it(self) -> None:
        calls, wipe = _wipe()
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])

        with _Request({"autonomy_policy": SUPERVISED}):
            await _run(wipe, svc, autonomy_policy=FULL)

        assert calls == ["db"]

    async def test_an_explicit_opt_out_is_honoured(self) -> None:
        calls, wipe = _wipe()
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])

        with _Request({"autonomy_policy": SUPERVISED}):
            await _run(wipe, svc, autonomy_policy=None)

        assert calls == ["db"]

    async def test_the_agents_own_channel_wins_over_the_requests(self) -> None:
        calls, wipe = _wipe()
        mine, theirs = _Channel(approve=True), _Channel(approve=False)
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])
        agent = Agent(tools=[wipe], llm_service=svc)
        agent._human_intervention = mine  # type: ignore[attr-defined]

        with _Request({"autonomy_policy": SUPERVISED, "human_intervention": theirs}):
            await agent.run("q")

        assert calls == ["db"]
        assert theirs.asked == []

    async def test_no_published_policy_keeps_the_destructive_guard_armed(self) -> None:
        """A request that publishes no policy leaves nothing to be gated by."""
        calls, wipe = _wipe()
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])

        with _Request({}):
            await _run(wipe, svc)

        assert calls == []
        assert "no approval policy" in _tool_result(svc).content

    async def test_a_fallback_policy_covers_a_context_without_one(self) -> None:
        """A streamed request carries no policy on its context."""
        calls, wipe = _wipe()
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])
        context: dict[str, Any] = {}
        budget = activate_budget(LoopBudget(limits=LoopLimits()))
        gate = activate_request_gate(context, autonomy_policy=SUPERVISED)
        try:
            await _run(wipe, svc)
        finally:
            deactivate_request_gate(gate)
            deactivate_budget(budget)

        assert calls == []
        assert "approval" in _tool_result(svc).content

    async def test_the_gate_is_unbound_after_the_request(self) -> None:
        with _Request({"autonomy_policy": SUPERVISED}):
            assert get_request_gate() is not None
        assert get_request_gate() is None


@pytest.mark.asyncio
class TestTheOrchestratorPublishesTheGate:
    async def test_process_binds_the_gate_for_its_handler(self) -> None:
        """End to end: a handler's nested agent is gated by ``process``'s policy."""
        from baselith.core.orchestration.orchestrator import Orchestrator

        calls, wipe = _wipe()
        seen: list[Any] = []

        class Handler:
            async def handle(self, query: str, context: dict[str, Any]) -> dict:
                seen.append(get_request_gate())
                svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])
                await Agent(tools=[wipe], llm_service=svc).run(query)
                return {"response": "done"}

        orchestrator = Orchestrator()
        orchestrator.register_handler("nested", Handler())

        await orchestrator.process("hello", intent="nested")

        assert seen and seen[0] is not None
        assert calls == []
        assert get_request_gate() is None


@pytest.mark.asyncio
class TestAStreamedRequestIsGatedToo:
    async def test_process_stream_publishes_the_orchestrators_policy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A streamed request's context carries no policy; the orchestrator's holds."""
        from collections.abc import AsyncIterator

        from baselith.core.orchestration.orchestrator import Orchestrator

        calls, wipe = _wipe()

        class Stream:
            async def handle(
                self, query: str, context: dict[str, Any]
            ) -> AsyncIterator[str]:
                assert "autonomy_policy" not in context
                svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])
                await Agent(tools=[wipe], llm_service=svc).run(query)
                yield "done"

        orchestrator = Orchestrator()
        orchestrator._stream_handlers["s"] = Stream()

        async def classify(query: str) -> str:
            return "s"

        monkeypatch.setattr(orchestrator, "classify_intent_async", classify)

        chunks = [c async for c in orchestrator.process_stream("q")]

        assert "".join(chunks) == "done"
        assert calls == []
        assert get_request_gate() is None


@pytest.mark.asyncio
class TestARequestPausesOnANestedAgent:
    async def test_process_answers_awaiting_approval_and_resumes_on_a_decision(
        self,
    ) -> None:
        """End to end: pause, a reviewer decides, the resumed handler's agent runs it."""
        from baselith.core.orchestration.checkpoint import record_approval_decision
        from baselith.core.orchestration.orchestrator import Orchestrator

        calls, wipe = _wipe()
        # One model for both passes: the resumed one replays the turn that asked
        # for the tool and only makes the call that never happened.
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])

        class Handler:
            async def handle(self, query: str, context: dict[str, Any]) -> dict:
                await Agent(tools=[wipe], llm_service=svc).run(query)
                return {"response": "done"}

        store = InMemoryCheckpointStore()
        orchestrator = Orchestrator(checkpoint_store=store, default_intent="nested")
        orchestrator.register_handler("nested", Handler())

        paused = await orchestrator.process("hello", intent="nested", run_id="req-9")

        assert paused["awaiting_approval"] is True
        assert paused["pending_approval"]["tool_name"] == "wipe"
        assert calls == []

        assert await record_approval_decision(store, "req-9", True, approver="alice")
        resumed = await orchestrator.process(
            "hello", intent="nested", run_id="req-9", resume=True
        )

        assert resumed["response"] == "done"
        assert calls == ["db"]
