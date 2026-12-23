"""The OpenAI text stream publishes its metered usage, cached tokens split out.

The terminal chunk of an ``include_usage`` stream carries the exact figures. The
provider read only its ``total_tokens``, so the stream's consumer priced the
turn from a tokenizer estimate with no cache buckets: a prompt served from
OpenAI's cache billed at the full input rate.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from baselith.core.models.pricing import ModelPrice
from baselith.core.services.llm.usage import Usage, billed_usage


def _chunk(text: str | None = None, usage: Any = None) -> dict[str, Any]:
    """One chunk as the text stream reads it: the decoded JSON object."""
    choices = [{"delta": {"content": text}}] if text is not None else []
    return {"choices": choices, "usage": usage}


class _Stream:
    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks

    def __aiter__(self) -> _Stream:
        self._it = iter(self._chunks)
        return self

    async def __anext__(self) -> Any:
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration from None


def _provider(chunks: list[Any]):
    # The SDK seam of the text stream: ``with_streaming_response.create`` is a
    # context manager whose response ``parse``s into the stream of chunks.
    response = MagicMock()
    response.parse = AsyncMock(return_value=_Stream(chunks))
    client = MagicMock()
    create = client.chat.completions.with_streaming_response.create
    create.return_value.__aenter__.return_value = response
    with patch(
        "baselith.core.services.llm.providers.openai_provider.openai"
    ) as mock_openai:
        mock_openai.AsyncOpenAI.return_value = client
        from baselith.core.services.llm.providers.openai_provider import OpenAIProvider

        provider = OpenAIProvider(api_key="sk-test")
        provider._ensure_client()
        return provider


_TERMINAL = {
    "prompt_tokens": 1000,
    "completion_tokens": 50,
    "total_tokens": 1050,
    "prompt_tokens_details": {"cached_tokens": 800},
}


@pytest.mark.asyncio
async def test_the_terminal_usage_chunk_is_published_with_the_cache_split() -> None:
    provider = _provider([_chunk("Hel"), _chunk("lo"), _chunk(usage=_TERMINAL)])
    sink: list[Usage] = []

    pieces = [p async for p in provider.generate_stream("hi", "gpt-5", usage_sink=sink)]

    assert [p[0] for p in pieces] == ["Hel", "lo", ""]
    assert pieces[-1][1] == 1050  # the cumulative count the stream always ended on
    assert sink == [Usage(input_tokens=200, output_tokens=50, cache_read_tokens=800)]


@pytest.mark.asyncio
async def test_cached_tokens_price_as_cached_not_as_fresh_input() -> None:
    provider = _provider([_chunk("x"), _chunk(usage=_TERMINAL)])
    sink: list[Usage] = []
    _ = [p async for p in provider.generate_stream("hi", "gpt-5", usage_sink=sink)]
    price = ModelPrice(input_usd_per_million=1.0, output_usd_per_million=8.0)

    billed = billed_usage(sink[-1], fallback_input=1000, fallback_total=1050)
    cost = price.estimate(
        billed.input_tokens,
        billed.output_tokens,
        cache_read_tokens=billed.cache_read_tokens,
    )
    flat = price.estimate(1000, 50)  # what the estimate-only path charged

    assert cost == pytest.approx((200 * 1.0 + 50 * 8.0 + 800 * 0.1) / 1_000_000)
    assert cost < flat


@pytest.mark.asyncio
async def test_no_sink_and_no_usage_chunk_change_nothing() -> None:
    provider = _provider([_chunk("a"), _chunk("b")])

    pieces = [p async for p in provider.generate_stream("hi", "gpt-5")]

    assert [p[0] for p in pieces] == ["a", "b"]


@pytest.mark.asyncio
async def test_a_stream_with_no_usage_chunk_publishes_nothing() -> None:
    provider = _provider([_chunk("a"), _chunk(usage=None)])
    sink: list[Usage] = []

    _ = [p async for p in provider.generate_stream("hi", "gpt-5", usage_sink=sink)]

    assert sink == []  # the caller falls back to its own estimate, as before
