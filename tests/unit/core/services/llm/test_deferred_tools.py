"""Tools loaded on demand: what each provider is sent, turn by turn."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from baselith.core.services.llm.deferred_tools import (
    mark_suggested,
    offered_tools,
    tools_for_turn,
)
from baselith.core.services.llm.messages import (
    Message,
    ToolResultBlock,
    ToolUseBlock,
)
from baselith.core.services.llm.model_capabilities import capabilities_for
from baselith.core.services.llm.providers._anthropic_messages import (
    _build_create_kwargs,
)
from baselith.core.services.llm.tool_calling import LLMResult, LLMToolSpec
from tests.unit.core.services.llm.test_messages_service import _service

pytestmark = pytest.mark.unit

MODEL = "claude-opus-5"


def _spec(name: str, deferred: bool = False, size: int = 1) -> LLMToolSpec:
    return LLMToolSpec(name=name, description="d" * size, deferred=deferred)


TOOLS = [_spec("search"), _spec("a", True), _spec("b", True), _spec("c", True)]


def _after(*loads: tuple[str, ...]) -> list[Message]:
    """A conversation in which each search loaded the names given."""
    history = [Message.user("go")]
    for i, names in enumerate(loads):
        call = ToolUseBlock(id=f"t{i}", name="search", input={"query": "q"})
        block = ToolResultBlock(
            tool_use_id=f"t{i}", content="Loaded", loaded_tools=names
        )
        history += [
            Message(role="assistant", content=[call]),
            Message.tool_results([block]),
        ]
    return history


def _names(tools: list[LLMToolSpec] | None) -> list[str]:
    return [spec.name for spec in tools or ()]


class TestOfferedTools:
    def test_a_list_with_nothing_deferred_is_returned_as_it_is(self) -> None:
        plain = [_spec("a"), _spec("b")]
        assert offered_tools(plain, _after()) is plain
        assert offered_tools(None, _after()) is None

    def test_loaded_tools_follow_in_the_order_they_were_loaded(self) -> None:
        offered = offered_tools(TOOLS, _after(("c",), ("a", "c")))
        assert _names(offered) == ["search", "c", "a"]
        assert not any(spec.deferred for spec in offered or ())

    def test_each_turn_only_appends(self) -> None:
        """What was sent before stays at the head, so its cached prefix does too."""
        first = _names(offered_tools(TOOLS, _after(("c",))))
        second = _names(offered_tools(TOOLS, _after(("c",), ("a",))))
        assert second[: len(first)] == first

    def test_an_unknown_name_is_ignored(self) -> None:
        assert _names(offered_tools(TOOLS, _after(("gone", "b")))) == ["search", "b"]

    def test_suggested_tools_are_shown_from_the_first_turn(self) -> None:
        tools = mark_suggested(TOOLS, ("b", "search", "gone"))
        assert _names(offered_tools(tools, _after())) == ["search", "b"]
        assert _names(offered_tools(tools, _after(("b", "a")))) == ["search", "b", "a"]
        assert [spec.name for spec in tools or () if spec.suggested] == ["b"]
        assert mark_suggested(TOOLS, ()) is TOOLS
        assert not any(spec.suggested for spec in TOOLS)


class TestToolsForTurn:
    def _provider(self, answer: Any) -> Any:
        return SimpleNamespace(supports_deferred_tools=lambda model: answer)

    def test_a_native_provider_gets_the_whole_list_every_turn(self) -> None:
        native = self._provider(True)
        assert tools_for_turn(native, "m", TOOLS, _after()) is TOOLS
        assert tools_for_turn(native, "m", TOOLS, _after(("a",))) is TOOLS

    @pytest.mark.parametrize(
        "provider",
        [
            SimpleNamespace(),
            SimpleNamespace(supports_deferred_tools=lambda model: False),
            Mock(),  # answers every attribute, with a truthy mock
        ],
    )
    def test_any_other_gets_the_offered_ones(self, provider: Any) -> None:
        assert _names(tools_for_turn(provider, "m", TOOLS, _after(("a",)))) == [
            "search",
            "a",
        ]

    def test_a_list_of_deferred_tools_only_is_never_sent(self) -> None:
        only = TOOLS[1:]
        assert tools_for_turn(self._provider(True), "m", only, _after()) == []


class TestAnthropicRequest:
    def _request(self, tools: list[LLMToolSpec], history: list[Message]) -> Any:
        return _build_create_kwargs(
            MODEL,
            history,
            system="s",
            tools=tools,
            tool_choice=None,
            response_format=None,
            kwargs={},
        )

    def test_deferred_tools_are_marked_and_the_others_are_not(self) -> None:
        sent = self._request(TOOLS, _after())["tools"]
        assert [t["name"] for t in sent if t.get("defer_loading")] == ["a", "b", "c"]
        assert "defer_loading" not in sent[0]

    def test_a_search_result_is_sent_as_references(self) -> None:
        wire = self._request(TOOLS, _after(("c", "gone")))["messages"]
        result = wire[-1]["content"][0]
        assert result["type"] == "tool_result"
        assert result["content"] == [{"type": "tool_reference", "tool_name": "c"}]

    def test_without_its_tool_in_the_request_the_result_stays_text(self) -> None:
        wire = self._request([_spec("search")], _after(("c",)))["messages"]
        assert "tool_reference" not in str(wire)
        assert "Loaded" in str(wire)

    def test_loading_a_tool_does_not_change_the_tool_list(self) -> None:
        assert (
            self._request(TOOLS, _after())["tools"]
            == self._request(TOOLS, _after(("a",)))["tools"]
        )

    def test_the_cache_breakpoint_is_on_the_last_tool_shown(self) -> None:
        tools = [_spec("x", size=6000), _spec("search"), _spec("a", True, 6000)]
        sent = self._request(tools, _after())["tools"]
        assert [t["name"] for t in sent if "cache_control" in t] == ["search"]

    def test_deferred_tools_do_not_make_the_prefix_long_enough(self) -> None:
        tools = [_spec("search"), _spec("a", True, 60_000)]
        sent = self._request(tools, _after())["tools"]
        assert not [t for t in sent if "cache_control" in t]


@pytest.mark.parametrize(
    ("model", "supported"),
    [
        ("claude-opus-5-5", True),
        ("claude-opus-5-6", True),
        ("claude-sonnet-5-6", True),
        ("claude-sonnet-4-6", True),
        ("claude-haiku-4-5", True),
        ("claude-3-5-sonnet-20241022", False),
        ("some-unlisted-model", False),
    ],
)
def test_which_models_defer(model: str, supported: bool) -> None:
    assert capabilities_for(model).supports_deferred_tools is supported


@pytest.mark.asyncio
class TestThroughTheService:
    async def _sent(self, **provider: Any) -> tuple[Any, list[str]]:
        service = _service()
        service.provider = Mock(supports_native_tools=True, **provider)
        answer = AsyncMock(return_value=LLMResult(text="ok"))
        service.provider.generate_messages = answer
        service.provider.generate_structured = answer
        await service.generate_messages(_after(("b",)), tools=TOOLS)
        return service, _names(answer.await_args.kwargs["tools"])

    async def test_a_native_provider(self) -> None:
        _, sent = await self._sent(
            supports_messages=True, supports_deferred_tools=lambda model: True
        )
        assert sent == ["search", "a", "b", "c"]

    async def test_a_provider_that_takes_messages(self) -> None:
        _, sent = await self._sent(supports_messages=True)
        assert sent == ["search", "b"]

    async def test_a_provider_that_takes_a_prompt(self) -> None:
        _, sent = await self._sent(supports_messages=False)
        assert sent == ["search", "b"]
