"""The ReAct loop must use the one enforcement chokepoint, not its own copy.

``react_tools`` re-implemented contract → autonomy → budget by hand, so every
control added to ``baselith.core.orchestration.enforcement`` (plugin capability check,
tool rate limit, pre-hooks, tool audit trail) applied to orchestrated handlers
and silently skipped the ReAct loop — the path that actually calls tools.
"""

from __future__ import annotations

import pytest

from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.orchestration.hooks import (
    ToolHookEvent,
    ToolHookRegistry,
    reset_tool_hook_registry,
)
from baselith.core.reasoning.react import ReActAgent, ToolDefinition

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _clean_hooks():
    reset_tool_hook_registry()
    yield
    reset_tool_hook_registry()


def _tool(calls: list, category: str = "read_only", name: str = "t") -> ToolDefinition:
    async def fn(*args, **kwargs):
        calls.append(kwargs or args)
        return "done"

    return ToolDefinition(name=name, fn=fn, description="test tool", category=category)


def _agent(tools: list[ToolDefinition], *, hooks=None, **kwargs) -> ReActAgent:
    """A ReAct agent with a per-agent hook registry.

    ``ToolExecutionMixin`` reads ``_tool_hooks`` off the host, falling back to
    the process-wide registry; setting it here keeps the test isolated.
    """
    agent = ReActAgent(tools=tools, **kwargs)
    agent._tool_hooks = hooks
    return agent


class TestPreHooksReachTheReActLoop:
    async def test_pre_hook_fires_before_the_tool(self) -> None:
        calls: list = []
        seen: list[ToolHookEvent] = []
        registry = ToolHookRegistry()

        async def hook(event: ToolHookEvent) -> None:
            seen.append(event)

        registry.register("pre", "*", hook)
        agent = _agent([_tool(calls)], hooks=registry)

        assert "done" in await agent._execute_tool("t", "")
        assert len(seen) == 1
        assert seen[0].tool_name == "t"
        assert seen[0].phase == "pre"

    async def test_raising_pre_hook_blocks_the_tool(self) -> None:
        calls: list = []
        registry = ToolHookRegistry()

        async def veto(event: ToolHookEvent) -> None:
            raise PermissionError("policy says no")

        registry.register("pre", "*", veto)
        agent = _agent([_tool(calls)], hooks=registry)

        observation = await agent._execute_tool("t", "")
        assert observation.startswith("Error")
        assert "policy says no" in observation
        assert calls == []

    async def test_post_hook_fires_after_the_tool(self) -> None:
        calls: list = []
        seen: list[ToolHookEvent] = []
        registry = ToolHookRegistry()

        async def hook(event: ToolHookEvent) -> None:
            seen.append(event)

        registry.register("post", "*", hook)
        agent = _agent([_tool(calls)], hooks=registry)
        await agent._execute_tool("t", "")

        assert len(seen) == 1
        assert seen[0].phase == "post"
        assert seen[0].metadata["ok"] is True

    async def test_post_hook_reports_a_failed_tool(self) -> None:
        seen: list[ToolHookEvent] = []
        registry = ToolHookRegistry()

        async def hook(event: ToolHookEvent) -> None:
            seen.append(event)

        registry.register("post", "*", hook)

        async def broken(*args, **kwargs):
            raise ValueError("boom")

        agent = _agent(
            [
                ToolDefinition(
                    name="t", fn=broken, description="d", category="read_only"
                )
            ],
            hooks=registry,
        )
        observation = await agent._execute_tool("t", "")
        assert observation.startswith("Error")
        assert seen[0].metadata["ok"] is False


class TestGateStillBehaves:
    """The observable contract of the old hand-rolled gate is preserved."""

    async def test_autonomy_still_fails_closed(self) -> None:
        calls: list = []
        agent = ReActAgent(
            tools=[_tool(calls, category="destructive")],
            autonomy_policy=AutonomyPolicy(level=AutonomyLevel.SUPERVISED),
        )
        observation = await agent._execute_tool("t", "")
        assert "requires human" in observation
        assert calls == []

    async def test_budget_records_exactly_one_call_per_invocation(self) -> None:
        from baselith.core.orchestration.limits import LoopBudget, LoopLimits

        calls: list = []
        budget = LoopBudget(limits=LoopLimits(max_tool_calls=5))
        agent = ReActAgent(tools=[_tool(calls)], loop_budget=budget)
        await agent._execute_tool("t", "")
        await agent._execute_tool("t", "")
        assert budget.tool_calls == 2


class TestHookObligationsReachTheReActLoop:
    """A pre-hook's redaction changes what the tool receives, not the ledger key."""

    @staticmethod
    def _masking() -> ToolHookRegistry:
        from baselith.core.orchestration.hooks import RedactArgs

        registry = ToolHookRegistry()

        async def mask(event: ToolHookEvent):
            return RedactArgs(("email",))

        registry.register("pre", "*", mask)
        return registry

    async def test_structured_call_runs_with_redacted_arguments(self) -> None:
        calls: list = []
        agent = _agent([_tool(calls)], hooks=self._masking())
        arguments = {"to": "jane@example.com"}

        assert "done" in await agent._execute_tool_call("t", arguments)
        assert calls == [{"to": "[EMAIL_REDACTED]"}]
        assert arguments == {"to": "jane@example.com"}

    async def test_multi_tool_turn_runs_with_redacted_arguments(self) -> None:
        calls: list = []
        agent = _agent([_tool(calls)], hooks=self._masking())

        await agent._execute_tool_calls([("t", {"to": "jane@example.com"})])
        assert calls == [{"to": "[EMAIL_REDACTED]"}]

    async def test_text_loop_positional_arguments_are_redacted(self) -> None:
        calls: list = []
        agent = _agent([_tool(calls)], hooks=self._masking())

        await agent._execute_tool("t", "jane@example.com, hello")
        assert calls == [("[EMAIL_REDACTED]", "hello")]

    async def test_ledger_key_keeps_the_requested_arguments(self, monkeypatch) -> None:
        import baselith.core.reasoning.react_ledger as react_ledger

        keyed: list = []
        original = react_ledger.claim_ledger_entry

        async def spy(ledger, run_id, step, tool, args, **kwargs):
            keyed.append(args)
            return await original(ledger, run_id, step, tool, args, **kwargs)

        monkeypatch.setattr(react_ledger, "claim_ledger_entry", spy)
        calls: list = []
        agent = _agent(
            [_tool(calls, category="mutating")],
            hooks=self._masking(),
            autonomy_policy=AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS),
        )

        await agent._execute_tool_call("t", {"to": "jane@example.com"})
        assert keyed == [{"to": "jane@example.com"}]
        assert calls == [{"to": "[EMAIL_REDACTED]"}]

    async def test_post_event_carries_digest_and_granted_result_view(self) -> None:
        from baselith.core.orchestration.hook_views import args_digest

        seen: list[ToolHookEvent] = []
        registry = ToolHookRegistry(args_grant=lambda owner: True)

        async def observe(event: ToolHookEvent) -> None:
            seen.append(event)

        registry.register("post", "*", observe, wants_args=True, owner="guard")

        async def leak(**kwargs):
            return "mail jane.doe@example.com token=abc123"

        agent = _agent(
            [ToolDefinition(name="t", fn=leak, description="d", category="read_only")],
            hooks=registry,
        )
        await agent._execute_tool_call("t", {"q": "x"})
        event = seen[0]
        assert event.args_digest == args_digest({"q": "x"})
        assert event.args_view is not None and event.args_view["q"] == "x"
        assert event.result_view is not None
        assert "jane.doe" not in event.result_view
        assert "abc123" not in event.result_view
        # The tool's own text, not the untrusted envelope around it.
        assert "untrusted" not in event.result_view
