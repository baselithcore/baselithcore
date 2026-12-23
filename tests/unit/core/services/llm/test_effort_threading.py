"""``effort`` reaches the provider on every LLMService path, not only text.

``generate_response`` has always taken ``effort=``; the structured
(``generate``), message (``generate_messages``) and streaming
(``generate_response_stream`` / ``generate_stream_events``) paths dropped it
before the provider call, so a caller asking for a thinking tier on an agent
turn got the family default instead. Every path now resolves the tier the
same way (explicit wins, else derived from ``task_category`` when
``thinking_enabled`` is set) and hands it to the provider as an ``effort``
kwarg; providers without a thinking API keep ignoring it.
"""

from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock, patch

import pytest

from baselith.core.services.llm.messages import Message
from baselith.core.services.llm.service import LLMService
from baselith.core.services.llm.stream_events import StreamEnd, generate_stream_events
from baselith.core.services.llm.structured import generate_typed
from baselith.core.services.llm.tool_calling import LLMResult, LLMToolSpec

pytestmark = pytest.mark.unit

HISTORY = [Message.user("hello")]


def _service(*, native: bool = True, thinking=False, provider: str = "ollama"):
    with patch("baselith.core.services.llm.service.get_llm_config") as mock_config:
        # "ollama" only keeps the factory from building a real client.
        mock_config.return_value = Mock(
            provider=provider,
            model="claude-opus-5",
            enable_cache=False,
            enable_native_tools=native,
            fallback_chain="",
            max_concurrent_requests=0,
            thinking_enabled=thinking,
        )
        return LLMService()


def _structured_provider() -> Mock:
    provider = Mock(supports_native_tools=True, supports_messages=True)
    provider.generate_structured = AsyncMock(return_value=LLMResult(text="ok"))
    provider.generate_messages = AsyncMock(return_value=LLMResult(text="ok"))
    provider.generate = AsyncMock(return_value=("{}", 3))
    return provider


@pytest.mark.asyncio
class TestStructuredPath:
    async def test_effort_reaches_the_native_structured_call(self):
        service = _service()
        service.provider = _structured_provider()

        await service.generate("p", effort="high")

        assert (
            service.provider.generate_structured.await_args.kwargs["effort"] == "high"
        )

    async def test_no_effort_means_no_kwarg(self):
        service = _service()
        service.provider = _structured_provider()

        await service.generate("p")

        assert "effort" not in service.provider.generate_structured.await_args.kwargs

    async def test_effort_reaches_the_prompt_coercion_call(self):
        """Native tools off: the text API serves the turn and gets the tier."""
        service = _service(native=False)
        service.provider = _structured_provider()

        await service.generate("p", effort="low")

        assert service.provider.generate.await_args.kwargs["effort"] == "low"

    async def test_an_explicit_off_is_kept_not_dropped(self):
        service = _service()
        service.provider = _structured_provider()

        await service.generate("p", effort="off")

        assert service.provider.generate_structured.await_args.kwargs["effort"] == "off"

    async def test_typed_generation_forwards_it(self):
        service = _service()
        service.provider = _structured_provider()
        service.provider.generate_structured = AsyncMock(
            return_value=LLMResult(text='{"value": 1}', native=True)
        )

        from pydantic import BaseModel

        class Answer(BaseModel):
            value: int

        await generate_typed(service, "p", Answer, effort="medium")

        assert (
            service.provider.generate_structured.await_args.kwargs["effort"] == "medium"
        )


@pytest.mark.asyncio
class TestMessagePath:
    async def test_effort_reaches_the_message_call(self):
        service = _service()
        service.provider = _structured_provider()

        await service.generate_messages(HISTORY, effort="xhigh")

        assert service.provider.generate_messages.await_args.kwargs["effort"] == "xhigh"

    async def test_no_effort_means_no_kwarg(self):
        service = _service()
        service.provider = _structured_provider()

        await service.generate_messages(HISTORY)

        assert "effort" not in service.provider.generate_messages.await_args.kwargs

    async def test_degraded_transcript_keeps_the_tier(self):
        """A provider without the message API still gets the caller's tier."""
        service = _service()
        service.provider = _structured_provider()
        service.provider.supports_messages = False

        await service.generate_messages(HISTORY, effort="high")

        assert (
            service.provider.generate_structured.await_args.kwargs["effort"] == "high"
        )

    async def test_effort_survives_the_fallback_chain_wrapper(self):
        service = _service()
        service.provider = _structured_provider()
        service.config.fallback_chain = "ollama:llama3.2"
        clone = Mock(supports_native_tools=True, supports_messages=True)
        clone.generate_messages = AsyncMock(return_value=LLMResult(text="ok"))
        service.provider.generate_messages = AsyncMock(
            side_effect=RuntimeError("primary down")
        )

        with patch(
            "baselith.core.services.llm.fallback_runtime._clone_service"
        ) as clone_service:
            clone_service.return_value = Mock(
                provider=clone, config=service.config, _concurrency_guard=nullcontext
            )
            await service.generate_messages(HISTORY, effort="low")

        assert clone.generate_messages.await_args.kwargs["effort"] == "low"


@pytest.mark.asyncio
class TestStreamingPaths:
    async def test_text_stream_forwards_effort(self):
        service = _service()
        seen: dict = {}

        async def _stream(prompt, model, **kwargs):
            seen.update(kwargs)
            yield "hi", 5

        service.provider = Mock(generate_stream=_stream)

        chunks = [c async for c in service.generate_response_stream("p", effort="high")]

        assert chunks == ["hi"]
        assert seen["effort"] == "high"

    async def test_text_stream_without_effort_sends_none(self):
        service = _service()
        seen: dict = {}

        async def _stream(prompt, model, **kwargs):
            seen.update(kwargs)
            yield "hi", 5

        service.provider = Mock(generate_stream=_stream)

        _ = [c async for c in service.generate_response_stream("p")]

        assert "effort" not in seen

    async def test_event_stream_buffered_branch_forwards_effort(self):
        service = _service(native=False)
        service.provider = _structured_provider()
        service.provider.generate = AsyncMock(return_value=("hello", 3))

        events = [e async for e in generate_stream_events(service, "p", effort="low")]

        assert isinstance(events[-1], StreamEnd)
        assert service.provider.generate.await_args.kwargs["effort"] == "low"

    async def test_event_stream_native_branch_forwards_effort(self):
        service = _service()
        seen: dict = {}

        async def _events(prompt, model, **kwargs):
            seen.update(kwargs)
            yield StreamEnd(LLMResult(text="done", native=True))

        service.provider = Mock(
            supports_native_tools=True, generate_structured_stream=_events
        )

        _ = [
            e
            async for e in generate_stream_events(
                service,
                "p",
                tools=[LLMToolSpec(name="t", description="d")],
                effort="max",
            )
        ]

        assert seen["effort"] == "max"


@pytest.mark.asyncio
class TestCategoryDerivation:
    """Same rule as the text path: explicit wins, else the category's default."""

    async def test_structured_derives_from_the_category_when_enabled(self):
        service = _service(thinking=True)
        service.provider = _structured_provider()

        await service.generate("p", task_category="planning")

        assert (
            service.provider.generate_structured.await_args.kwargs["effort"] == "high"
        )

    async def test_messages_derive_from_the_category_when_enabled(self):
        service = _service(thinking=True)
        service.provider = _structured_provider()

        await service.generate_messages(HISTORY, task_category="summarization")

        assert service.provider.generate_messages.await_args.kwargs["effort"] == "low"

    async def test_a_category_that_maps_to_off_sends_off(self):
        service = _service(thinking=True)
        service.provider = _structured_provider()

        await service.generate("p", task_category="classification")

        assert service.provider.generate_structured.await_args.kwargs["effort"] == "off"

    async def test_explicit_effort_wins_over_the_category(self):
        service = _service(thinking=True)
        service.provider = _structured_provider()

        await service.generate("p", task_category="planning", effort="low")

        assert service.provider.generate_structured.await_args.kwargs["effort"] == "low"

    async def test_disabled_setting_derives_nothing(self):
        service = _service(thinking=False)
        service.provider = _structured_provider()

        await service.generate("p", task_category="planning")
        await service.generate_messages(HISTORY, task_category="planning")

        assert "effort" not in service.provider.generate_structured.await_args.kwargs
        assert "effort" not in service.provider.generate_messages.await_args.kwargs

    async def test_a_test_double_config_never_enables_derivation(self):
        """Only a real ``True`` turns it on: a Mock attribute is truthy."""
        service = _service(thinking=Mock())
        service.provider = _structured_provider()

        await service.generate("p", task_category="planning")

        assert "effort" not in service.provider.generate_structured.await_args.kwargs

    async def test_unknown_category_derives_nothing(self):
        service = _service(thinking=True)
        service.provider = _structured_provider()

        await service.generate("p", task_category="mystery")

        assert "effort" not in service.provider.generate_structured.await_args.kwargs
