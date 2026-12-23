"""Where a cache breakpoint is worth placing depends on the model and on the whole prefix."""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.services.llm.messages import Message
from baselith.core.services.llm.model_capabilities import prompt_cache_min_chars
from baselith.core.services.llm.providers._anthropic_mapping import (
    _PROMPT_CACHE_MIN_CHARS,
    _build_prefix,
    _build_system_param,
    shown_tool_chars,
)
from baselith.core.services.llm.providers._anthropic_messages import (
    _build_create_kwargs,
)
from baselith.core.services.llm.tool_calling import LLMToolSpec

pytest.importorskip("anthropic")


def _tool(name: str, chars: int) -> dict[str, Any]:
    return {"name": name, "description": "d" * chars, "input_schema": {}}


def _marked(value: Any) -> bool:
    return isinstance(value, list) and "cache_control" in value[-1]


class TestFloorPerFamily:
    @pytest.mark.parametrize(
        "model",
        [
            "claude-opus-5",
            "claude-opus-5-5",
            "claude-opus-5-6",
            "claude-sonnet-5-6",
            "claude-fable-5-2",
            "claude-haiku-5-5",
            "claude-sonnet-5-5",
            "us.anthropic.claude-opus-5-v1:0",
            "claude-opus-6",  # not listed: read as a 5.x-or-later family
        ],
    )
    def test_the_5x_families_cache_from_512_tokens(self, model: str) -> None:
        assert prompt_cache_min_chars(model) == 2048

    @pytest.mark.parametrize(
        "model",
        [
            "claude-sonnet-5",
            "claude-sonnet-4-6",
            "claude-opus-4-8",
            "claude-opus-4-7",
            "claude-haiku-4-5",
            "gpt-5",
            "",
        ],
    )
    def test_the_floor_is_never_raised_above_the_general_one(self, model: str) -> None:
        # Families that need more than 1024 tokens are not listed on purpose:
        # an ignored breakpoint costs nothing, a missing one costs the cache.
        assert prompt_cache_min_chars(model) == _PROMPT_CACHE_MIN_CHARS


class TestCumulativePrefix:
    def test_small_tools_and_a_small_system_prompt_are_one_cacheable_prefix(
        self,
    ) -> None:
        tools = [_tool("a", 2500)]
        system = "s" * 2500
        assert shown_tool_chars(tools) < _PROMPT_CACHE_MIN_CHARS
        assert not _marked(_build_system_param(system))

        marked_tools, system_param, prefix = _build_prefix(tools, system)

        assert marked_tools is not None
        assert "cache_control" not in marked_tools[-1]
        assert _marked(system_param)
        assert prefix == shown_tool_chars(tools) + len(system)

    def test_a_prefix_under_the_floor_is_left_unmarked(self) -> None:
        marked_tools, system_param, _ = _build_prefix([_tool("a", 500)], "s" * 500)
        assert marked_tools is not None
        assert "cache_control" not in marked_tools[-1]
        assert system_param == "s" * 500

    def test_a_deferred_tool_does_not_count(self) -> None:
        tools = [{**_tool("a", 5000), "defer_loading": True}]
        _, system_param, prefix = _build_prefix(tools, "s" * 500)
        assert system_param == "s" * 500
        assert prefix == 500

    def test_without_tools_the_system_prompt_is_measured_alone(self) -> None:
        tools, system_param, prefix = _build_prefix(None, "s" * 5000)
        assert tools is None
        assert _marked(system_param)
        assert prefix == 5000

    def test_the_text_on_the_wire_is_unchanged(self) -> None:
        _, system_param, _ = _build_prefix([_tool("a", 2500)], "s" * 2500)
        assert system_param[0]["text"] == "s" * 2500


class TestMessageRequest:
    def _kwargs(self, model: str, *, system: str, tool_chars: int) -> dict[str, Any]:
        return _build_create_kwargs(
            model,
            [Message.user("hello")],
            tools=[
                LLMToolSpec(name="lookup", description="d" * tool_chars, parameters={})
            ],
            tool_choice=None,
            response_format=None,
            system=system,
            kwargs={},
        )

    def test_a_5x_model_caches_a_prefix_the_general_floor_would_skip(self) -> None:
        kwargs = self._kwargs("claude-opus-5", system="s" * 1500, tool_chars=1000)
        assert _marked(kwargs["system"])

    def test_a_1024_token_family_keeps_the_general_floor(self) -> None:
        kwargs = self._kwargs("claude-sonnet-4-6", system="s" * 1500, tool_chars=1000)
        assert kwargs["system"] == "s" * 1500

    def test_at_most_three_breakpoints_are_spent(self) -> None:
        kwargs = self._kwargs("claude-opus-5", system="s" * 6000, tool_chars=6000)
        spent = sum("cache_control" in tool for tool in kwargs["tools"])
        spent += sum("cache_control" in block for block in kwargs["system"])
        spent += sum(
            "cache_control" in block
            for message in kwargs["messages"]
            if isinstance(message["content"], list)
            for block in message["content"]
        )
        assert spent == 3
