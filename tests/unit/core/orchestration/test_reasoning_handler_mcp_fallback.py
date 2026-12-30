"""``strategy="react"`` with no tools uses the mounted MCP servers' tools.

The fallback only fills in what the caller left out. Every guard the loop
applies to a hand-built tool applies to these (the server's autonomy category,
the approval gate, name validation), a run whose own persisted tools could not
be rebuilt never swaps them for different ones, and with nothing mounted the
request behaves exactly as before: Tree of Thoughts with a warning.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

import baselith.core.config.mcp as mcp_config_module
from baselith.core.config.mcp import MCPConfig
from baselith.core.mcp.client_types import MCPToolInfo
from baselith.core.mcp.declarative import set_mounted_pool
from baselith.core.orchestration.checkpoint_inputs import UNRESOLVED_TOOLS_KEY
from baselith.core.orchestration.handlers.reasoning import ReasoningHandler
from baselith.core.reasoning.react import ToolDefinition

pytestmark = [pytest.mark.contract]


class _Pool:
    """Duck-typed mounted pool: a fixed listing, a call log, a listing counter."""

    def __init__(self, listing: dict[str, list[MCPToolInfo]]) -> None:
        self._listing = listing
        self.listed = 0
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    async def list_all_tools(self) -> dict[str, list[MCPToolInfo]]:
        self.listed += 1
        return self._listing

    async def call_tool(
        self, server_name: str, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> Any:
        self.calls.append((server_name, tool_name, arguments))
        return "12:00"


def _tool(name: str) -> MCPToolInfo:
    return MCPToolInfo(name=name, description="what it does", input_schema={})


@pytest.fixture(autouse=True)
def _declared_servers(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    config = MCPConfig(
        MCP_SERVERS={
            "clock": {
                "url": "https://c.example.com/mcp",
                "autonomy_category": "read_only",
            },
            "files": {
                "url": "https://f.example.com/mcp",
                "autonomy_category": "destructive",
            },
        }
    )
    monkeypatch.setattr(mcp_config_module, "_mcp_config", config)
    set_mounted_pool(None)
    yield
    set_mounted_pool(None)


def _handler(*responses: str) -> ReasoningHandler:
    handler = ReasoningHandler()
    handler._llm_service = AsyncMock()
    handler._llm_service.generate_response = AsyncMock(side_effect=list(responses))
    handler._tot_engine = AsyncMock()
    handler._tot_engine.solve = AsyncMock(
        return_value={"solution": "tot-answer", "steps": []}
    )
    return handler


def _mount(pool: _Pool) -> None:
    set_mounted_pool(pool)  # type: ignore[arg-type]


@pytest.mark.asyncio
class TestFallbackToMountedTools:
    async def test_react_without_tools_runs_over_the_mounted_servers_tools(
        self,
    ) -> None:
        pool = _Pool({"clock": [_tool("now")]})
        _mount(pool)
        handler = _handler(
            "Thought: ask the clock.\nAction: clock__now()",
            "Thought: done.\nFinal Answer: it is 12:00",
        )

        result = await handler.handle("what time is it?", {"strategy": "react"})

        assert result["metadata"]["strategy"] == "react"
        assert result["response"] == "it is 12:00"
        assert pool.calls == [("clock", "now", {})]
        handler._tot_engine.solve.assert_not_called()

    async def test_the_model_is_shown_the_mounted_tools(self) -> None:
        _mount(_Pool({"clock": [_tool("now")]}))
        handler = _handler("Final Answer: ok")

        await handler.handle("q", {"strategy": "react"})

        system_prompt = handler._llm_service.generate_response.call_args[1][
            "system_prompt"
        ]
        assert "clock__now" in system_prompt

    async def test_a_destructive_server_is_gated_like_any_destructive_tool(
        self,
    ) -> None:
        pool = _Pool({"files": [_tool("rm")]})
        _mount(pool)
        handler = _handler(
            "Thought: delete it.\nAction: files__rm()",
            "Final Answer: could not",
        )

        result = await handler.handle("clean up", {"strategy": "react"})

        # The default supervised policy needs a person's approval, and none is
        # reachable: the call is refused before it leaves the process.
        assert pool.calls == []
        assert result["response"] == "could not"
        assert any("requires human approval" in step for step in result["steps"])

    async def test_a_read_only_server_is_not_gated(self) -> None:
        pool = _Pool({"clock": [_tool("now")]})
        _mount(pool)
        handler = _handler("Action: clock__now()", "Final Answer: ok")

        await handler.handle("q", {"strategy": "react"})

        assert len(pool.calls) == 1


@pytest.mark.asyncio
class TestFallbackOnlyFillsWhatWasLeftOut:
    async def test_tools_the_caller_supplied_win_and_the_pool_is_not_read(
        self,
    ) -> None:
        pool = _Pool({"clock": [_tool("now")]})
        _mount(pool)
        handler = _handler("Final Answer: mine")

        async def search(q: str) -> str:
            return q

        result = await handler.handle(
            "q",
            {
                "strategy": "react",
                "react_tools": [
                    ToolDefinition(name="search", fn=search, description="s")
                ],
            },
        )

        assert result["response"] == "mine"
        assert pool.listed == 0

    async def test_an_explicit_empty_list_is_not_asking_for_the_mounted_tools(
        self,
    ) -> None:
        pool = _Pool({"clock": [_tool("now")]})
        _mount(pool)
        handler = _handler()

        result = await handler.handle("q", {"strategy": "react", "react_tools": []})

        assert result["response"] == "tot-answer"
        assert pool.listed == 0

    async def test_other_strategies_never_read_the_pool(self) -> None:
        pool = _Pool({"clock": [_tool("now")]})
        _mount(pool)
        handler = _handler()

        await handler.handle("q", {"strategy": "mcts"})
        await handler.handle("q", {})

        assert pool.listed == 0

    async def test_a_resumed_run_whose_tools_were_lost_is_not_given_other_tools(
        self,
    ) -> None:
        pool = _Pool({"clock": [_tool("now")]})
        _mount(pool)
        handler = _handler()

        result = await handler.handle(
            "q", {"strategy": "react", UNRESOLVED_TOOLS_KEY: ["search"]}
        )

        assert result["error"] is True
        assert result["metadata"]["error"] == "resume_tools_unresolved"
        assert pool.listed == 0


@pytest.mark.asyncio
class TestNothingToFallBackTo:
    async def test_nothing_mounted_runs_tree_of_thoughts_as_before(self) -> None:
        handler = _handler()

        result = await handler.handle("q", {"strategy": "react"})

        assert result["response"] == "tot-answer"
        assert result["metadata"]["requested_strategy"] == "react"

    async def test_mounted_servers_that_offer_no_tool_run_tree_of_thoughts(
        self,
    ) -> None:
        _mount(_Pool({"clock": []}))
        handler = _handler()

        result = await handler.handle("q", {"strategy": "react"})

        assert result["response"] == "tot-answer"

    async def test_a_listing_that_fails_reads_as_no_tools(self) -> None:
        pool = _Pool({})
        pool.list_all_tools = AsyncMock(side_effect=RuntimeError("down"))  # type: ignore[method-assign]
        _mount(pool)
        handler = _handler()

        result = await handler.handle("q", {"strategy": "react"})

        assert result["response"] == "tot-answer"
