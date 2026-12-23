"""What a provider does with the ``effort`` kwarg every service path now sends.

Anthropic renders it (adaptive thinking plus ``output_config.effort`` on the
families that take one) on all four of its request builders, and never lets a
thinking request meet a forced tool choice, which the API refuses. Every other
provider must keep ignoring the hint: forwarding it to an SDK that does not
know the field is a ``TypeError`` or an HTTP 400.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from baselith.core.services.llm.messages import Message
from baselith.core.services.llm.tool_calling import LLMToolSpec, ToolChoice
from tests.unit.core.services.llm.anthropic_fakes import stream_of

pytestmark = pytest.mark.unit

MODERN = "claude-opus-5"
TOOL = LLMToolSpec(name="lookup", description="d", parameters={"type": "object"})


def _anthropic_response(text="ok"):
    response = MagicMock()
    block = MagicMock()
    block.type = "text"
    block.text = text
    response.content = [block]
    response.stop_reason = "end_turn"
    response.stop_details = None
    response.usage.input_tokens = 10
    response.usage.output_tokens = 5
    response.usage.cache_creation_input_tokens = 0
    response.usage.cache_read_input_tokens = 0
    return response


def _anthropic(client):
    with patch(
        "baselith.core.services.llm.providers.anthropic_provider.anthropic"
    ) as sdk:
        sdk.AsyncAnthropic.return_value = client
        sdk.NOT_GIVEN = "not_given"
        from baselith.core.services.llm.providers.anthropic_provider import (
            AnthropicProvider,
        )

        provider = AnthropicProvider(api_key="sk-ant-test")
        provider._ensure_client()
        return provider


def _anthropic_client():
    client = MagicMock()
    client.messages.create = AsyncMock(return_value=_anthropic_response())
    client.messages.stream = stream_of(client.messages.create)
    return client


class _EmptyStream:
    def __aiter__(self):
        async def _gen():
            return
            yield

        return _gen()


@pytest.mark.asyncio
class TestAnthropicRendersEffort:
    async def test_structured_request_carries_the_tier(self):
        client = _anthropic_client()
        await _anthropic(client).generate_structured("hi", MODERN, effort="high")

        sent = client.messages.create.call_args.kwargs
        assert sent["thinking"] == {"type": "adaptive"}
        assert sent["output_config"] == {"effort": "high"}

    async def test_message_request_carries_the_tier(self):
        client = _anthropic_client()
        await _anthropic(client).generate_messages(
            [Message.user("hi")], MODERN, effort="medium"
        )

        sent = client.messages.create.call_args.kwargs
        assert sent["thinking"] == {"type": "adaptive"}
        assert sent["output_config"] == {"effort": "medium"}

    async def test_text_stream_request_carries_the_tier(self):
        client = MagicMock()
        stream = MagicMock()
        stream.__aenter__ = AsyncMock(return_value=_EmptyStream())
        stream.__aexit__ = AsyncMock()
        client.messages.stream.return_value = stream

        _ = [
            c
            async for c in _anthropic(client).generate_stream(
                "hi", MODERN, effort="low"
            )
        ]

        sent = client.messages.stream.call_args.kwargs
        assert sent["output_config"] == {"effort": "low"}

    async def test_no_effort_sends_neither_thinking_nor_output_config(self):
        client = _anthropic_client()
        await _anthropic(client).generate_structured("hi", MODERN)

        sent = client.messages.create.call_args.kwargs
        assert "thinking" not in sent
        assert "output_config" not in sent


@pytest.mark.asyncio
class TestThinkingNeverMeetsAForcedToolChoice:
    """The API refuses a forced ``tool_choice`` while thinking is on."""

    @pytest.mark.parametrize("mode", ["any", "tool"])
    async def test_structured_drops_thinking_when_the_choice_is_forced(self, mode):
        client = _anthropic_client()
        choice = ToolChoice(mode=mode, name="lookup" if mode == "tool" else None)

        await _anthropic(client).generate_structured(
            "hi", MODERN, tools=[TOOL], tool_choice=choice, effort="high"
        )

        sent = client.messages.create.call_args.kwargs
        assert sent["tool_choice"]["type"] == mode
        assert "thinking" not in sent

    async def test_messages_drop_thinking_when_the_choice_is_forced(self):
        client = _anthropic_client()

        await _anthropic(client).generate_messages(
            [Message.user("hi")],
            MODERN,
            tools=[TOOL],
            tool_choice=ToolChoice(mode="any"),
            effort="high",
        )

        sent = client.messages.create.call_args.kwargs
        assert sent["tool_choice"]["type"] == "any"
        assert "thinking" not in sent

    async def test_an_auto_choice_keeps_thinking(self):
        client = _anthropic_client()

        await _anthropic(client).generate_structured(
            "hi",
            MODERN,
            tools=[TOOL],
            tool_choice=ToolChoice(mode="auto"),
            effort="high",
        )

        sent = client.messages.create.call_args.kwargs
        assert sent["thinking"] == {"type": "adaptive"}

    async def test_a_forced_choice_without_effort_is_untouched(self):
        client = _anthropic_client()

        await _anthropic(client).generate_structured(
            "hi", MODERN, tools=[TOOL], tool_choice=ToolChoice(mode="any")
        )

        sent = client.messages.create.call_args.kwargs
        assert sent["tool_choice"]["type"] == "any"
        assert "thinking" not in sent


def _chat_response():
    response = MagicMock()
    message = MagicMock()
    message.content = "ok"
    message.refusal = None
    message.tool_calls = []
    choice = MagicMock()
    choice.message = message
    choice.finish_reason = "stop"
    response.choices = [choice]
    response.usage.prompt_tokens = 3
    response.usage.completion_tokens = 2
    response.usage.total_tokens = 5
    response.usage.prompt_tokens_details = None
    return response


class _ChatStream:
    def __aiter__(self):
        async def _gen():
            return
            yield

        return _gen()


def _text_stream(client):
    """Fake the SDK seam the text stream reads; returns the ``create`` mock.

    ``chat.completions.with_streaming_response.create(...)`` is a context
    manager whose response ``parse``s into the stream of chunks.
    """
    response = MagicMock()
    response.parse = AsyncMock(return_value=_ChatStream())
    create = MagicMock()
    create.return_value.__aenter__.return_value = response
    client.chat.completions.with_streaming_response.create = create
    return create


@pytest.mark.asyncio
class TestOpenAIWireProvidersIgnoreIt:
    """OpenAI and vLLM speak Chat Completions, which rejects an unknown field."""

    def _client(self):
        client = MagicMock()
        client.chat.completions.create = AsyncMock(return_value=_chat_response())
        return client

    def _openai(self, client):
        with patch(
            "baselith.core.services.llm.providers.openai_provider.openai"
        ) as sdk:
            sdk.AsyncOpenAI.return_value = client
            from baselith.core.services.llm.providers.openai_provider import (
                OpenAIProvider,
            )

            provider = OpenAIProvider(api_key="sk-test")
            provider._ensure_client()
            return provider

    def _vllm(self, client):
        with patch(
            "baselith.core.services.llm.providers.openai_provider.openai"
        ) as sdk:
            sdk.AsyncOpenAI.return_value = client
            from baselith.core.services.llm.providers.vllm_provider import VLLMProvider

            provider = VLLMProvider(api_base="http://gpu:8000")
            provider._ensure_client()
            return provider

    @pytest.mark.parametrize("make", ["_openai", "_vllm"])
    async def test_structured_does_not_forward_it(self, make):
        client = self._client()
        provider = getattr(self, make)(client)

        await provider.generate_structured("hi", "gpt-5", effort="high")

        assert "effort" not in client.chat.completions.create.call_args.kwargs

    @pytest.mark.parametrize("make", ["_openai", "_vllm"])
    async def test_messages_do_not_forward_it(self, make):
        client = self._client()
        provider = getattr(self, make)(client)

        await provider.generate_messages([Message.user("hi")], "gpt-5", effort="high")

        assert "effort" not in client.chat.completions.create.call_args.kwargs

    @pytest.mark.parametrize("make", ["_openai", "_vllm"])
    async def test_text_stream_does_not_forward_it(self, make):
        client = MagicMock()
        create = _text_stream(client)
        provider = getattr(self, make)(client)

        _ = [c async for c in provider.generate_stream("hi", "gpt-5", effort="high")]

        assert "effort" not in create.call_args.kwargs


@pytest.mark.asyncio
class TestLocalAndGoogleProvidersIgnoreIt:
    async def test_ollama_structured_does_not_forward_it(self):
        with patch(
            "baselith.core.services.llm.providers.ollama_provider.ollama"
        ) as sdk:
            client = MagicMock()
            client.chat = AsyncMock(
                return_value={
                    "message": {"content": "ok"},
                    "prompt_eval_count": 3,
                    "eval_count": 2,
                }
            )
            sdk.AsyncClient.return_value = client
            from baselith.core.services.llm.providers.ollama_provider import (
                OllamaProvider,
            )

            provider = OllamaProvider(api_base="http://localhost:11434")
            provider._ensure_client()
            result = await provider.generate_structured(
                "hi", "llama3.2", effort="high", temperature=0.2
            )

        assert result.text == "ok"
        sent = client.chat.call_args.kwargs
        assert "effort" not in sent
        assert sent["options"] == {"temperature": 0.2}

    async def test_gemini_structured_does_not_forward_it(self):
        from types import SimpleNamespace

        from baselith.core.services.llm.providers.gemini_provider import GeminiProvider

        provider = GeminiProvider(api_key="k")
        client = MagicMock()
        client.aio.models.generate_content = AsyncMock(
            return_value=SimpleNamespace(
                text="ok",
                function_calls=[],
                usage_metadata=SimpleNamespace(
                    prompt_token_count=1, candidates_token_count=1
                ),
            )
        )
        provider._client = client

        await provider.generate_structured("hi", "gemini-2.5-flash", effort="high")

        sent = client.aio.models.generate_content.await_args.kwargs
        assert "effort" not in sent
        assert "effort" not in sent["config"]
