"""Prompt-cache breakpoints on the plain-text path (stream and non-stream).

The agent path (``generate_messages``) sends a message list and marks the end of
the conversation. The text path sent one user string, so a RAG turn - whose
prompt is ``history, then the retrieved chunks, then the question`` - could
never read its history back from the cache. A :class:`SegmentedPrompt` says
where the stable prefix ends; the Anthropic provider splits the user turn there
and marks the split. The characters on the wire are the same.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from baselith.core.services.llm.prompt_parts import SegmentedPrompt
from tests.unit.core.services.llm.anthropic_fakes import stream_of

pytestmark = pytest.mark.asyncio

_EPHEMERAL = {"type": "ephemeral"}


class TestSegmentedPrompt:
    async def test_it_is_the_same_text_as_a_plain_string(self) -> None:
        prompt = SegmentedPrompt("abcdef", breakpoints=(2, 4))

        assert prompt == "abcdef"
        assert isinstance(prompt, str)
        assert prompt.breakpoints == (2, 4)
        assert "".join(text for text, _ in prompt.blocks()) == "abcdef"

    async def test_blocks_mark_where_the_prefix_ends(self) -> None:
        prompt = SegmentedPrompt("abcdef", breakpoints=(2, 4))

        assert prompt.blocks() == [("ab", True), ("cd", True), ("ef", False)]

    @pytest.mark.parametrize("bad", [(0,), (6,), (7,), (-1,)])
    async def test_a_boundary_outside_the_text_is_dropped(self, bad: Any) -> None:
        assert SegmentedPrompt("abcdef", breakpoints=bad).breakpoints == ()

    async def test_boundaries_are_sorted_and_unique(self) -> None:
        assert SegmentedPrompt("abcdef", breakpoints=(4, 2, 4)).breakpoints == (2, 4)

    async def test_any_string_operation_returns_a_plain_string(self) -> None:
        derived = SegmentedPrompt("abcdef", breakpoints=(2,)) + "!"

        assert type(derived) is str  # boundaries no longer describe the text


def _provider(client: MagicMock):
    with patch(
        "baselith.core.services.llm.providers.anthropic_provider.anthropic"
    ) as mock_anthropic:
        mock_anthropic.AsyncAnthropic.return_value = client
        mock_anthropic.NOT_GIVEN = "not_given"
        from baselith.core.services.llm.providers.anthropic_provider import (
            AnthropicProvider,
        )

        provider = AnthropicProvider(api_key="sk-ant-test")
        provider._ensure_client()
        return provider


class _EmptyStream:
    def __aiter__(self) -> _EmptyStream:
        return self

    async def __anext__(self) -> Any:
        raise StopAsyncIteration


def _stream_client() -> MagicMock:
    client = MagicMock()
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=_EmptyStream())
    manager.__aexit__ = AsyncMock()
    client.messages.stream.return_value = manager
    return client


async def _sent_user_content(prompt: str, system: str = "") -> Any:
    client = _stream_client()
    provider = _provider(client)
    _ = [
        c
        async for c in provider.generate_stream(
            prompt, "claude-sonnet-4-5", system=system
        )
    ]
    return client.messages.stream.call_args.kwargs["messages"][0]["content"]


def _flatten(content: Any) -> str:
    return content if isinstance(content, str) else "".join(b["text"] for b in content)


class TestStreamPathBlocks:
    async def test_a_plain_prompt_is_sent_exactly_as_before(self) -> None:
        assert await _sent_user_content("x" * 9000) == "x" * 9000

    async def test_the_stable_prefix_is_split_off_and_marked(self) -> None:
        prefix, rest = "h" * 5000, "q" * 300
        content = await _sent_user_content(SegmentedPrompt(prefix + rest, (5000,)))

        assert content == [
            {"type": "text", "text": prefix, "cache_control": _EPHEMERAL},
            {"type": "text", "text": rest},
        ]

    async def test_the_characters_on_the_wire_do_not_change(self) -> None:
        text = ("h" * 3000) + ("m" * 2000) + ("q" * 300)
        content = await _sent_user_content(SegmentedPrompt(text, (3000, 5000)))

        assert _flatten(content) == text

    async def test_a_prefix_below_the_cacheable_floor_stays_a_plain_string(
        self,
    ) -> None:
        text = ("h" * 500) + ("q" * 300)

        assert await _sent_user_content(SegmentedPrompt(text, (500,))) == text

    async def test_the_system_prompt_counts_toward_the_floor(self) -> None:
        # 3000 chars of history alone is under the floor; with a 1500-char
        # system prompt ahead of it the cumulative prefix is over it.
        text = ("h" * 3000) + ("q" * 300)
        content = await _sent_user_content(
            SegmentedPrompt(text, (3000,)), system="s" * 1500
        )

        assert isinstance(content, list)
        assert content[0]["cache_control"] == _EPHEMERAL

    async def test_the_switch_turns_the_breakpoints_off(self) -> None:
        text = ("h" * 5000) + ("q" * 300)
        with patch(
            "baselith.core.services.llm.providers._anthropic_mapping._PROMPT_CACHE_ENABLED",
            False,
        ):
            assert await _sent_user_content(SegmentedPrompt(text, (5000,))) == text

    async def test_at_most_three_content_breakpoints_are_spent(self) -> None:
        text = "x" * 6000 + "q" * 100
        content = await _sent_user_content(
            SegmentedPrompt(text, (4100, 4500, 5000, 5500))
        )

        marked = [b for b in content if "cache_control" in b]
        assert len(marked) == 3
        assert _flatten(content) == text


class TestNonStreamPathBlocks:
    async def test_generate_splits_the_same_way(self) -> None:
        client = MagicMock()
        response = MagicMock()
        block = MagicMock(type="text", text="ok")
        response.content = [block]
        response.stop_reason = "end_turn"
        response.usage.input_tokens = 1
        response.usage.output_tokens = 1
        response.usage.cache_creation_input_tokens = 0
        response.usage.cache_read_input_tokens = 0
        client.messages.create = AsyncMock(return_value=response)
        client.messages.stream = stream_of(client.messages.create)
        provider = _provider(client)
        prefix, rest = "h" * 5000, "q" * 300

        await provider.generate(
            SegmentedPrompt(prefix + rest, (5000,)), "claude-sonnet-4-5"
        )

        content = client.messages.create.call_args.kwargs["messages"][0]["content"]
        assert content[0] == {
            "type": "text",
            "text": prefix,
            "cache_control": _EPHEMERAL,
        }
        assert content[1] == {"type": "text", "text": rest}
