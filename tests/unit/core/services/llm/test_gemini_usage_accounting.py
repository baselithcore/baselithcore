"""Gemini usage accounting: thinking and cached tokens reach the cost gates.

``usage_metadata`` splits a call into ``prompt_token_count`` (cached tokens
included), ``cached_content_token_count``, ``candidates_token_count`` (the
answer), ``thoughts_token_count`` (billed as output) and
``tool_use_prompt_token_count`` (billed as input). The provider used to add the
first and the third and publish nothing to ``usage_sink``, so a thinking model
under-counted its output and a cache read was billed as fresh input.

The SDK is an optional extra and is not installed in the test environment:
every response here is a ``SimpleNamespace`` with the SDK's field names.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr

from baselith.core.models.pricing import estimate_cost
from baselith.core.services.llm.errors import LLMRefusalError
from baselith.core.services.llm.providers._gemini_response import usage_from_gemini
from baselith.core.services.llm.providers.gemini_provider import GeminiProvider
from baselith.core.services.llm.usage import Usage

pytestmark = [pytest.mark.unit]

MODEL = "gemini-3.8-flash"


def _metadata(
    prompt=1000, cached=400, candidates=200, thoughts=300, tool_use=50
) -> SimpleNamespace:
    return SimpleNamespace(
        prompt_token_count=prompt,
        cached_content_token_count=cached,
        candidates_token_count=candidates,
        thoughts_token_count=thoughts,
        tool_use_prompt_token_count=tool_use,
        total_token_count=prompt + candidates + thoughts + tool_use,
    )


def _response(*, usage=None, text="hello", finish="STOP", calls=None):
    return SimpleNamespace(
        text=text,
        function_calls=calls or [],
        candidates=[SimpleNamespace(finish_reason=finish, finish_message=None)],
        prompt_feedback=None,
        usage_metadata=usage if usage is not None else _metadata(),
    )


def _provider(response=None, stream=None) -> GeminiProvider:
    provider = GeminiProvider(api_key=SecretStr("k"))
    client = MagicMock()
    client.aio.models.generate_content = AsyncMock(return_value=response)

    async def _open(**_kwargs):
        async def _chunks():
            for chunk in stream or []:
                yield chunk

        return _chunks()

    client.aio.models.generate_content_stream = AsyncMock(side_effect=_open)
    provider._client = client
    return provider


class TestUsageFromGemini:
    def test_every_bucket_lands_where_gemini_bills_it(self) -> None:
        usage = usage_from_gemini(_response())

        # 1000 prompt tokens of which 400 came from the cache; the 50 tokens a
        # server-side tool fed back bill as input.
        assert usage.input_tokens == 650
        assert usage.cache_read_tokens == 400
        # 200 answer tokens plus the 300 thinking tokens, billed as output.
        assert usage.output_tokens == 500
        assert usage.cache_write_tokens == 0
        assert usage.estimated is False

    def test_the_buckets_add_up_to_the_total_gemini_reports(self) -> None:
        raw = _metadata()

        assert usage_from_gemini(_response(usage=raw)).total == raw.total_token_count

    def test_no_thinking_and_no_cache_is_the_plain_prompt_and_candidates(self) -> None:
        usage = usage_from_gemini(
            _response(usage=_metadata(prompt=10, cached=0, candidates=5, thoughts=0))
        )

        assert (usage.input_tokens, usage.output_tokens) == (60, 5)

    def test_the_fields_a_model_does_not_report_read_as_zero(self) -> None:
        raw = SimpleNamespace(prompt_token_count=10, candidates_token_count=5)

        assert usage_from_gemini(SimpleNamespace(usage_metadata=raw)) == Usage(
            input_tokens=10, output_tokens=5
        )

    def test_a_cached_count_above_the_prompt_is_clamped(self) -> None:
        usage = usage_from_gemini(
            _response(usage=_metadata(prompt=100, cached=900, tool_use=0))
        )

        assert usage.cache_read_tokens == 100
        assert usage.input_tokens == 0

    @pytest.mark.parametrize("bad", [None, -5, True, "12", 1.5, MagicMock()])
    def test_a_counter_that_is_not_a_count_reads_as_zero(self, bad) -> None:
        raw = SimpleNamespace(
            prompt_token_count=bad,
            cached_content_token_count=bad,
            candidates_token_count=bad,
            thoughts_token_count=bad,
            tool_use_prompt_token_count=bad,
        )

        assert usage_from_gemini(SimpleNamespace(usage_metadata=raw)).is_empty

    def test_a_response_without_metadata_has_no_usage(self) -> None:
        assert usage_from_gemini(SimpleNamespace(usage_metadata=None)).is_empty
        assert usage_from_gemini(SimpleNamespace()).is_empty


class TestGenerate:
    async def test_publishes_one_metered_record_and_the_billed_total(self) -> None:
        sink: list[Usage] = []
        provider = _provider(_response())

        text, tokens = await provider.generate("hi", MODEL, usage_sink=sink)

        assert text == "hello"
        assert sink == [
            Usage(input_tokens=650, output_tokens=500, cache_read_tokens=400)
        ]
        # Thinking and tool-use tokens are in the total the caller books.
        assert tokens == 1550

    async def test_works_without_a_sink(self) -> None:
        provider = _provider(_response())

        _, tokens = await provider.generate("hi", MODEL)

        assert tokens == 1550

    async def test_a_response_without_metadata_publishes_nothing(self) -> None:
        sink: list[Usage] = []
        provider = _provider(_response(usage=SimpleNamespace()))

        _, tokens = await provider.generate("hi", MODEL, usage_sink=sink)

        assert sink == []
        assert tokens == 0

    async def test_a_refusal_is_billed_before_it_raises(self) -> None:
        sink: list[Usage] = []
        provider = _provider(_response(text="", finish="SAFETY"))

        with pytest.raises(LLMRefusalError):
            await provider.generate("hi", MODEL, usage_sink=sink)

        assert len(sink) == 1
        assert sink[0].output_tokens == 500


class TestGenerateStructured:
    async def test_the_result_carries_the_split(self) -> None:
        sink: list[Usage] = []
        provider = _provider(_response())

        result = await provider.generate_structured("hi", MODEL, usage_sink=sink)

        expected = Usage(input_tokens=650, output_tokens=500, cache_read_tokens=400)
        assert result.usage == expected
        assert result.tokens_used == 1550
        assert sink == [expected]

    async def test_a_tool_call_turn_is_metered_too(self) -> None:
        call = SimpleNamespace(id=None, name="lookup", args={"q": "x"})
        provider = _provider(_response(text=None, calls=[call]))

        result = await provider.generate_structured("hi", MODEL)

        assert result.stop_reason == "tool_use"
        assert result.usage.output_tokens == 500


class TestGenerateStream:
    @staticmethod
    def _chunks():
        # Gemini sends cumulative metadata on every chunk; the last is final.
        return [
            _response(
                text="a",
                usage=_metadata(
                    prompt=1000, cached=400, candidates=1, thoughts=0, tool_use=0
                ),
            ),
            _response(
                text="b",
                usage=_metadata(
                    prompt=1000, cached=400, candidates=40, thoughts=0, tool_use=0
                ),
            ),
            _response(
                text="",
                usage=_metadata(
                    prompt=1000, cached=400, candidates=200, thoughts=300, tool_use=0
                ),
            ),
        ]

    async def test_publishes_the_final_figure_once(self) -> None:
        sink: list[Usage] = []
        provider = _provider(stream=self._chunks())

        pieces = [
            p async for p in provider.generate_stream("hi", MODEL, usage_sink=sink)
        ]

        # The last chunk has no text and the billed figure: it is passed on too.
        assert [text for text, _ in pieces] == ["a", "b", ""]
        # The running count is the cumulative figure, the first chunk's included.
        assert [tokens for _, tokens in pieces] == [1001, 1040, 1500]
        assert sink == [
            Usage(input_tokens=600, output_tokens=500, cache_read_tokens=400)
        ]

    async def test_a_stream_without_metadata_publishes_nothing(self) -> None:
        sink: list[Usage] = []
        chunk = _response(text="a", usage=SimpleNamespace())
        provider = _provider(stream=[chunk])

        pieces = [
            p async for p in provider.generate_stream("hi", MODEL, usage_sink=sink)
        ]

        assert pieces == [("a", 0)]
        assert sink == []

    async def test_a_refusal_mid_stream_still_books_what_was_metered(self) -> None:
        sink: list[Usage] = []
        refused = _response(text="", finish="SAFETY", usage=_metadata(tool_use=0))
        provider = _provider(stream=[refused])

        with pytest.raises(LLMRefusalError):
            _ = [
                p async for p in provider.generate_stream("hi", MODEL, usage_sink=sink)
            ]

        assert len(sink) == 1


class TestCostGatesSeeIt:
    """The numbers the gates book, end to end through the service."""

    @staticmethod
    def _service(response):
        from baselith.core.config.services import LLMConfig
        from baselith.core.services.llm.service import LLMService

        config = LLMConfig(provider="gemini", model=MODEL, LLM_API_KEY=SecretStr("k"))
        service = LLMService(config=config, enable_cache=False)
        service.cost_tracker = None
        assert isinstance(service.provider, GeminiProvider)
        client = MagicMock()
        client.aio.models.generate_content = AsyncMock(return_value=response)
        service.provider._client = client
        return service

    @pytest.fixture(autouse=True)
    def _isolated_token_ledger(self):
        from baselith.core.middleware.cost_control import _cost_context

        token = _cost_context.set(None)
        try:
            yield
        finally:
            _cost_context.reset(token)

    async def test_the_tenant_ledger_prices_thinking_and_the_cache_read(
        self, monkeypatch
    ) -> None:
        booked: list[float] = []

        async def _record(usd, **_kwargs):
            booked.append(usd)

        monkeypatch.setattr(
            "baselith.core.quotas.cost_enforcement.record_tenant_llm_cost", _record
        )
        service = self._service(_response())

        await service.generate_response("hi")

        metered = estimate_cost(MODEL, 650, 500, cache_read_tokens=400)
        # What the pre-metering path booked: prompt plus candidates only.
        before = estimate_cost(MODEL, 1000, 200)
        assert booked == [pytest.approx(metered)]
        assert metered != pytest.approx(before)

    async def test_the_caller_receives_the_record_it_can_cost(self) -> None:
        sink: list[Usage] = []
        service = self._service(_response())

        await service.generate_response("hi", usage_sink=sink)

        assert sink == [
            Usage(input_tokens=650, output_tokens=500, cache_read_tokens=400)
        ]
