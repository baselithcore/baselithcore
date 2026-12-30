"""Both agent loops over tools that are searched for, and a resumed run."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.agent import Agent
from baselith.core.agent._durable_turns import decode_message, encode_message
from baselith.core.config import orchestration as orchestration_config
from baselith.core.config.orchestration import OrchestrationConfig
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.orchestration.contract import ContractViolationError
from baselith.core.orchestration.handlers.reasoning import ReasoningHandler
from baselith.core.reasoning.react import ReActAgent, ToolDefinition
from baselith.core.reasoning.tool_search import search_tool, searchable
from baselith.core.services.llm.deferred_tools import offered_tools
from baselith.core.services.llm.messages import Message, ToolResultBlock
from tests.unit.core.agent.test_agent_turn_replay import (
    _answer,
    _calls,
    _Crash,
    _fresh,
    _Model,
    _reload,
)

pytestmark = pytest.mark.unit


class _Recording(_Model):
    """Records what a provider without deferral would be shown at each turn."""

    def __init__(self, turns: list[Any]) -> None:
        super().__init__(turns)
        self.shown: list[list[str]] = []
        self.sent: list[list[str]] = []
        self.config = SimpleNamespace(enable_native_tools=True)
        self.provider = SimpleNamespace(supports_native_tools=True)

    async def generate_messages(self, messages: Any, **kwargs: Any) -> Any:
        tools = kwargs.get("tools") or []
        self.sent.append([spec.name for spec in tools])
        self.shown.append([s.name for s in offered_tools(tools, messages) or ()])
        return await super().generate_messages(messages, **kwargs)


def _tool(name: str, description: str) -> ToolDefinition:
    def run(**_: Any) -> str:
        return f"{name} ran"

    return ToolDefinition(
        name=name,
        fn=run,
        description=description,
        category="read_only",
        parameters={"type": "object", "properties": {"x": {"type": "string"}}},
    )


FAQ = _tool("faq", "Answer a common question")
HIDDEN = searchable(
    [
        _tool("refund", "Give money back for a charge"),
        _tool("forecast", "Weather of the next days"),
        _tool("invoice", "Write an invoice"),
    ]
)
EVERYTHING = ["faq", "refund", "forecast", "invoice", "search_tools"]
SEARCH_THEN_USE = (
    _calls(("search_tools", {"query": "weather"})),
    _calls(("forecast", {"x": "Oslo"})),
)


def _agent(model: Any, tools: list[ToolDefinition] | None = None) -> Agent[Any]:
    return Agent(tools=tools or [FAQ, *HIDDEN], llm_service=model, loop_limits=None)


@pytest.mark.asyncio
class TestTheTypedAgent:
    async def test_a_search_makes_the_tool_available_to_the_next_turn(self) -> None:
        model = _Recording([*SEARCH_THEN_USE, _answer("sunny")])
        result = await _agent(model).run("hello")
        assert model.shown == [
            ["faq", "search_tools"],
            ["faq", "search_tools", "forecast"],
            ["faq", "search_tools", "forecast"],
        ]
        assert model.sent == [EVERYTHING] * 3  # the list itself never changes
        assert result.tool_calls_made == ["search_tools", "forecast"]

    async def test_what_fits_the_request_is_shown_from_the_start(self) -> None:
        model = _Recording([_answer("ok")])
        await _agent(model).run("refund ch_9")
        assert model.shown == [["faq", "search_tools", "refund"]]

    async def test_a_search_that_failed_loads_nothing(self) -> None:
        model = _Recording(
            [_calls(("search_tools", {"wrong": "weather"})), _answer("ok")]
        )
        await _agent(model).run("hello")
        assert model.shown[1] == ["faq", "search_tools"]

    async def test_without_searchable_tools_nothing_changes(self) -> None:
        model = _Recording([_answer("ok")])
        await _agent(model, [FAQ]).run("hello")
        assert model.sent == model.shown == [["faq"]]

    async def test_the_callers_own_search_tool_is_used(self) -> None:
        class Embedder:
            async def encode(self, texts: list[str], **_: Any) -> list[list[float]]:
                known = ("weather", "tempo")
                return [[float(any(k in t.lower() for k in known)), 0.1] for t in texts]

        model = _Recording([_answer("ok")])
        tools = [FAQ, *HIDDEN, search_tool(HIDDEN, Embedder())]
        await _agent(model, tools).run("che tempo fa?")
        assert "forecast" in model.shown[0]

    async def test_a_resumed_run_is_shown_the_tools_it_had_loaded(self) -> None:
        """Even when the search would now answer something else."""
        store = InMemoryCheckpointStore()
        first = _Recording([*SEARCH_THEN_USE, _Crash])
        with pytest.raises(_Crash):
            await _agent(first).run("hello", checkpoint=await _fresh(store, "r"))

        agent = _agent(resumed := _Recording([_answer("sunny")]))
        finder = agent._tools["search_tools"].finder

        async def nothing(query: str) -> tuple[str, ...]:
            return ()

        finder.search = nothing  # type: ignore[union-attr, attr-defined]
        await agent.run("hello", checkpoint=await _reload(store, "r"))
        assert resumed.calls == 1
        assert resumed.shown == [first.shown[2]]


class TestTheRecordedTurn:
    def test_loaded_tools_survive_the_record(self) -> None:
        block = ToolResultBlock(tool_use_id="t", content="c", loaded_tools=("a", "b"))
        message = Message.tool_results([block])
        assert decode_message(encode_message(message)) == message

    def test_the_record_of_any_other_result_is_what_it_was(self) -> None:
        """Its digest is the key of the runs already stored."""
        message = Message.tool_results([ToolResultBlock(tool_use_id="t", content="c")])
        assert encode_message(message)["content"] == [
            {
                "type": "tool_result",
                "tool_use_id": "t",
                "content": "c",
                "is_error": False,
            }
        ]


@pytest.mark.asyncio
async def test_the_react_loop_searches_too() -> None:
    model = _Recording([*SEARCH_THEN_USE, _answer("sunny")])
    agent = ReActAgent([FAQ, *HIDDEN], llm_service=model, native_tools=True)
    assert (await agent.run("invoice, please")).final_answer == "sunny"
    assert model.sent == [EVERYTHING] * 3
    assert model.shown == [
        ["faq", "search_tools", "invoice"],
        ["faq", "search_tools", "invoice", "forecast"],
        ["faq", "search_tools", "invoice", "forecast"],
    ]


def test_the_text_loop_lists_every_tool_and_no_search() -> None:
    agent = ReActAgent([FAQ, *HIDDEN, search_tool(HIDDEN)], native_tools=False)
    prompt = agent._build_system_prompt()
    assert all(f"- {tool.name}: " in prompt for tool in (FAQ, *HIDDEN))
    assert "search_tools" not in prompt


@pytest.mark.asyncio
async def test_a_service_without_the_message_api_gets_the_loaded_tools() -> None:
    class Legacy:
        def __init__(self) -> None:
            self.turns = [*SEARCH_THEN_USE, _answer("sunny")]
            self.shown: list[list[str]] = []

        async def generate(self, prompt: str, **kwargs: Any) -> Any:
            self.shown.append([spec.name for spec in kwargs["tools"]])
            return self.turns.pop(0)

    legacy = Legacy()
    await _agent(legacy).run("hello")
    assert legacy.shown[0] == ["faq", "search_tools"]
    assert legacy.shown[1] == ["faq", "search_tools", "forecast"]


class _Contract:
    def __init__(self, *allowed: str) -> None:
        self.allowed = allowed

    def check_tool_call(self, name: str) -> None:
        if name not in self.allowed:
            raise ContractViolationError(name)


class TestTheHandler:
    TOOLS = (FAQ, *(_tool(t.name, t.description) for t in HIDDEN))

    @pytest.fixture(autouse=True)
    def _config(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        self.config = OrchestrationConfig(tool_search_above=3)
        monkeypatch.setattr(
            orchestration_config, "get_orchestration_config", lambda: self.config
        )
        yield

    def _behind(self, tools: Any = None, contract: Any = None) -> list[Any]:
        return ReasoningHandler()._behind_search(list(tools or self.TOOLS), contract)

    def test_above_the_limit_every_tool_is_searched_for(self) -> None:
        *tools, search = self._behind()
        assert [t.name for t in tools] == [t.name for t in self.TOOLS]
        assert all(t.searchable for t in tools)
        assert search.name == "search_tools"

    @pytest.mark.parametrize("limit", [0, 4])
    def test_off_or_at_the_limit_they_are_shown(self, limit: int) -> None:
        self.config = OrchestrationConfig(tool_search_above=limit)
        assert self._behind() == list(self.TOOLS)

    def test_a_contract_without_the_search_tool_shows_them(self) -> None:
        names = [t.name for t in self.TOOLS]
        assert self._behind(contract=_Contract(*names)) == list(self.TOOLS)
        allowed = self._behind(contract=_Contract(*names, "search_tools"))
        assert allowed[-1].name == "search_tools"

    def test_a_tool_that_has_the_name_shows_them(self) -> None:
        tools = [*self.TOOLS, _tool("search_tools", "Mine")]
        assert self._behind(tools) == tools

    @pytest.mark.parametrize("semantic", [False, True])
    def test_by_meaning_only_when_asked(self, semantic: bool) -> None:
        self.config = OrchestrationConfig(
            tool_search_above=3, tool_search_semantic=semantic
        )
        embedder = self._behind()[-1].finder._embedder
        assert (embedder is not None) is semantic
        if semantic:
            assert not embedder.loaded  # built by the first search, not here

    @pytest.mark.asyncio
    async def test_end_to_end(self) -> None:
        handler = ReasoningHandler()
        model = _Recording([*SEARCH_THEN_USE, _answer("sunny")])
        handler._llm_service = model
        result = await handler.handle(
            "hello", {"strategy": "react", "react_tools": list(self.TOOLS)}
        )
        assert result["response"] == "sunny"
        assert model.shown[0] == ["search_tools"]
        assert "forecast" in model.shown[1]
