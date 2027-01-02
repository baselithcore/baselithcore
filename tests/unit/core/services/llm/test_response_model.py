"""The model that answered, as the provider named it, on every record of a call."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from baselith.core.agent._durable_turns import decode_result, encode_result
from baselith.core.config.services import LLMConfig
from baselith.core.services.llm import fallback_runtime
from baselith.core.services.llm.messages import Message
from baselith.core.services.llm.providers._gemini_response import usage_from_gemini
from baselith.core.services.llm.service import LLMService
from baselith.core.services.llm.tool_calling import LLMResult
from baselith.core.services.llm.usage import (
    Usage,
    billed_usage,
    publish_model,
    publish_usage,
    reported_model,
)
from baselith.core.services.llm.usage_outbox import OutboxRecord, _record
from baselith.core.services.llm.usage_sinks import UsageReport
from tests.unit.core.services.llm.booking_harness import booked_request

pytestmark = pytest.mark.unit

ASKED, ANSWERED = "gpt-4o", "gpt-4o-2024-08-06"


class _Provider:
    """Answers as *answers*; ``None`` is a server that does not say."""

    supports_native_tools = True
    supports_messages = True
    supports_streaming_tools = False

    def __init__(self, answers: str | None, *, metered: bool = True) -> None:
        counts = (100, 20) if metered else (0, 0)
        self.usage = Usage(*counts, response_model=answers)
        self.stall = False

    async def generate(self, prompt: str, model: str, **kwargs: Any) -> Any:
        publish_usage(kwargs, self.usage)
        return "hello", self.usage.total or 120

    async def generate_stream(
        self, prompt: str, model: str, **kwargs: Any
    ) -> AsyncIterator[tuple[str, int]]:
        publish_model(kwargs, SimpleNamespace(model=self.usage.response_model))
        yield "hello", 110
        if self.stall:
            await asyncio.Event().wait()
        publish_usage(kwargs, self.usage)
        yield "", self.usage.total

    async def generate_messages(self, messages: Any, model: str, **_: Any) -> LLMResult:
        return LLMResult(text="hello", usage=self.usage)

    async def generate_structured(self, prompt: str, model: str, **_: Any) -> LLMResult:
        return LLMResult(text="hello", usage=self.usage)


def _service(provider: _Provider, chain: str = "") -> LLMService:
    config = LLMConfig(
        provider="openai",
        model=ASKED,
        fallback_chain=chain,
        enable_cache=False,
        api_key="test-key-not-a-real-credential",
    )
    with patch.object(LLMService, "_create_provider", return_value=provider):
        return LLMService(config=config, enable_cache=False)


async def _text(service: LLMService) -> None:
    await service.generate_response("hi")


async def _stream(service: LLMService) -> None:
    async for _ in service.generate_response_stream("hi"):
        pass


async def _messages(service: LLMService) -> None:
    result = await service.generate_messages([Message.user("hi")])
    assert result.response_model == service.provider.usage.response_model


async def _structured(service: LLMService) -> None:
    await service.generate("hi")


PATHS = [_text, _stream, _messages, _structured]


@pytest.mark.parametrize("path", PATHS)
async def test_the_answering_model_is_recorded_beside_the_requested_one(
    path: Any,
) -> None:
    async with booked_request() as books:
        await path(_service(_Provider(ANSWERED)))

    (report,) = books.reports
    assert (report.model, report.response_model) == (ASKED, ANSWERED)
    span = books.span(f"chat {ASKED}")
    assert span["gen_ai.request.model"] == ASKED
    assert span["gen_ai.response.model"] == ANSWERED


@pytest.mark.parametrize("path", PATHS)
async def test_a_provider_that_does_not_say_leaves_it_empty(path: Any) -> None:
    async with booked_request() as books:
        await path(_service(_Provider(None)))

    (report,) = books.reports
    assert report.response_model is None
    assert "gen_ai.response.model" not in books.span(f"chat {ASKED}")


@pytest.mark.parametrize("path", PATHS)
async def test_an_unmetered_answer_still_names_its_model(path: Any) -> None:
    async with booked_request() as books:
        await path(_service(_Provider(ANSWERED, metered=False)))

    (report,) = books.reports
    assert report.usage.estimated
    assert report.response_model == ANSWERED


async def test_an_abandoned_stream_still_names_its_model() -> None:
    provider = _Provider(ANSWERED)
    provider.stall = True
    async with booked_request() as books:
        stream = _service(provider).generate_response_stream("hi")
        assert await anext(stream) == "hello"
        await stream.aclose()

    (report,) = books.reports
    assert report.usage.estimated
    assert report.response_model == ANSWERED


@pytest.mark.parametrize("path", PATHS)
async def test_a_fallback_reports_the_model_that_answered(
    path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Down(_Provider):
        async def generate(self, prompt: str, model: str, **kwargs: Any) -> Any:
            publish_usage(kwargs, self.usage)
            raise RuntimeError("down after it answered")

        async def generate_stream(self, *_: Any, **kwargs: Any) -> Any:
            publish_model(kwargs, SimpleNamespace(model=ANSWERED))
            raise RuntimeError("down")
            yield

        async def generate_messages(self, *_: Any, **__: Any) -> LLMResult:
            raise RuntimeError("down")

        generate_structured = generate_messages

    service = _service(_Down(ANSWERED), chain="ollama:llama3.2")
    backup = _service(_Provider(None, metered=False))
    clone = lambda *_: backup  # noqa: E731
    monkeypatch.setattr(fallback_runtime, "_clone_service", clone)
    monkeypatch.setattr(
        "baselith.core.services.llm._stream_fallback._clone_service", clone
    )
    async with booked_request() as books:
        if path is _messages:
            result = await service.generate_messages([Message.user("hi")])
            assert result.response_model is None
        else:
            await path(service)

        # The backup says nothing, and the primary's word is not its own.
        assert books.reports[-1].usage.estimated
        assert books.reports[-1].model == "ollama/llama3.2"
        assert books.reports[-1].response_model is None

        backup.provider = _Provider("llama3.2:3b-q4")
        books.spans.clear()
        if path is _messages:
            result = await service.generate_messages([Message.user("hi")])
            assert result.response_model == "llama3.2:3b-q4"
        else:
            await path(service)

    assert books.reports[-1].response_model == "llama3.2:3b-q4"
    assert books.span(f"chat {ASKED}")["gen_ai.response.model"] == "llama3.2:3b-q4"


def test_a_caller_that_costs_the_call_is_never_handed_an_empty_record() -> None:
    service = _service(_Provider(ANSWERED, metered=False))
    sink: list[Usage] = []

    asyncio.run(service.generate_response("hi", usage_sink=sink))

    assert sink[-1].total > 0
    assert sink[-1].response_model == ANSWERED


def test_gemini_names_the_version_that_answered() -> None:
    meta = SimpleNamespace(prompt_token_count=3, candidates_token_count=2)
    answer = SimpleNamespace(usage_metadata=meta, model_version="gemini-3.8-flash-001")

    assert usage_from_gemini(answer).response_model == "gemini-3.8-flash-001"


@pytest.mark.parametrize("value", [None, "", 7, object()])
def test_only_a_name_is_a_name(value: object) -> None:
    assert reported_model({"model": value}) is None
    assert reported_model(SimpleNamespace(model=value)) is None


def test_it_survives_sums_estimates_and_the_trips_between_processes() -> None:
    usage = Usage(1, 2, response_model=ANSWERED, embedding=True)

    assert Usage(5, 5).merge(usage).response_model == ANSWERED
    empty = Usage(response_model=ANSWERED)
    billed = billed_usage(empty, fallback_input=3, fallback_total=9)
    assert (billed.total, billed.response_model) == (9, ANSWERED)

    record = OutboxRecord.from_json(
        _record(UsageReport(model=ASKED, usage=usage)).to_json()
    )
    assert record is not None
    assert record.to_report().response_model == ANSWERED
    assert record.to_report().usage.embedding

    result = LLMResult(text="x", usage=usage)
    replayed = decode_result(encode_result(result, Message(role="assistant")))
    assert replayed.response_model == ANSWERED


def test_counts_alone_make_two_records_equal() -> None:
    assert Usage(1, 2, response_model="a") == Usage(1, 2)
