"""The OpenAI Responses provider end to end against a fake client.

The fake ``responses.create`` returns SDK-validated ``Response`` objects built
from the fixtures; nothing here needs a key. What these tests cannot prove is
that the live service accepts the replayed items; the services guide says so.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import openai
import pytest

from baselith.core.resilience.circuit_breaker import (
    CircuitBreakerError,
    CircuitState,
    _circuit_breakers,
    get_circuit_breaker,
)
from baselith.core.services.llm._message_types import (
    Message,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
)
from baselith.core.services.llm.errors import (
    LLMClientError,
    LLMConnectionError,
    LLMRateLimitError,
    LLMRefusalError,
    LLMServerError,
    LLMTimeoutError,
)
from baselith.core.services.llm.messages import message_from_result
from baselith.core.services.llm.tool_calling import (
    LLMToolSpec,
    ResponseFormat,
    ToolChoice,
)
from baselith.core.services.llm.usage import Usage
from tests.unit.core.services.llm.openai_responses_support import (
    MODEL,
    load,
    make_provider,
    raw,
    sdk_error,
    sent,
)

pytestmark = pytest.mark.unit

WEATHER = LLMToolSpec(
    name="get_weather",
    description="Weather for a city",
    parameters={
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
)


@pytest.mark.asyncio
class TestToolCallRoundTrip:
    async def test_two_turns_replay_the_reasoning_next_to_the_tool_result(self):
        provider, client = make_provider(
            load("reasoning_function_call"), load("text_only")
        )
        history = [Message.user("weather in Rome?")]

        first = await provider.generate_messages(
            history, MODEL, tools=[WEATHER], system="be brief"
        )

        assert [c.name for c in first.tool_calls] == ["get_weather"]
        assert first.stop_reason == "tool_use"
        assert sent(client)["tools"][0]["name"] == "get_weather"
        assert sent(client)["tool_choice"] == "auto"
        assert sent(client)["instructions"] == "be brief"

        # The agent loop appends the turn it was handed, then the tool result.
        history.append(message_from_result(first))
        history.append(
            Message.tool_results(
                [ToolResultBlock(tool_use_id=first.tool_calls[0].id, content="21C")]
            )
        )
        second = await provider.generate_messages(history, MODEL, tools=[WEATHER])

        assert second.text == "Paris is the capital of France."
        replayed = sent(client, 1)["input"]
        assert replayed[1:3] == raw("reasoning_function_call")["output"]
        assert replayed[3] == {
            "type": "function_call_output",
            "call_id": "call_weather",
            "output": "21C",
        }
        assert sent(client, 1)["store"] is False

    async def test_a_forced_tool_choice_is_the_flat_function_form(self):
        provider, client = make_provider(load("reasoning_function_call"))

        await provider.generate_messages(
            [Message.user("hi")],
            MODEL,
            tools=[WEATHER],
            tool_choice=ToolChoice.forced("get_weather"),
        )

        assert sent(client)["tool_choice"] == {
            "type": "function",
            "name": "get_weather",
        }

    async def test_generate_structured_returns_calls_and_the_replayable_turn(self):
        provider, client = make_provider(load("parallel_function_calls"))

        result = await provider.generate_structured(
            "weather and time in Rome", MODEL, tools=[WEATHER]
        )

        assert [c.id for c in result.tool_calls] == ["call_a", "call_b"]
        assert isinstance(result.message.content[0], ThinkingBlock)
        assert sent(client)["input"][0]["role"] == "user"


@pytest.mark.asyncio
class TestStructuredOutput:
    async def test_a_json_schema_request_returns_the_json_text(self):
        provider, client = make_provider(load("structured_output"))
        schema = {
            "type": "object",
            "properties": {"city": {"type": "string"}, "temp_c": {"type": "integer"}},
            "required": ["city", "temp_c"],
            "additionalProperties": False,
        }

        result = await provider.generate_structured(
            "weather in Rome",
            MODEL,
            response_format=ResponseFormat(schema=schema, name="weather"),
        )

        assert result.text == '{"city":"Rome","temp_c":21}'
        assert sent(client)["text"]["format"]["type"] == "json_schema"
        assert sent(client)["text"]["format"]["schema"] == schema

    async def test_the_message_path_takes_a_response_format_too(self):
        provider, client = make_provider(load("structured_output"))

        await provider.generate_messages(
            [Message.user("weather")],
            MODEL,
            response_format=ResponseFormat(schema={"type": "object"}, name="w"),
        )

        assert sent(client)["text"]["format"]["name"] == "w"


@pytest.mark.asyncio
class TestPlainGenerate:
    async def test_text_and_the_metered_total_come_back(self):
        provider, _ = make_provider(load("text_only"))

        text, tokens = await provider.generate("capital of France?", MODEL)

        assert text == "Paris is the capital of France."
        assert tokens == 29

    async def test_a_refusal_raises_unless_the_caller_allows_it(self):
        provider, _ = make_provider(load("refusal"), load("refusal"))

        with pytest.raises(LLMRefusalError):
            await provider.generate("bad", MODEL)

        text, _ = await provider.generate("bad", MODEL, allow_refusal=True)
        assert text == ""

    async def test_a_truncated_answer_is_logged_not_raised(self):
        provider, _ = make_provider(load("incomplete_max_output_tokens"))

        with patch(
            "baselith.core.services.llm.providers.openai_responses_provider.logger"
        ) as log:
            text, _ = await provider.generate("hi", MODEL)

        assert text == ""
        assert log.warning.call_args.args[0] == "llm_response_truncated"


@pytest.mark.asyncio
class TestUsagePublication:
    async def test_the_metered_record_goes_to_the_sink_once_per_call(self):
        provider, _ = make_provider(
            load("reasoning_function_call"), load("text_only"), load("text_only")
        )
        sink: list[Usage] = []

        await provider.generate_messages([Message.user("a")], MODEL, usage_sink=sink)
        assert sink == [Usage(input_tokens=20, output_tokens=64, cache_read_tokens=100)]
        await provider.generate("b", MODEL, usage_sink=sink)
        await provider.generate_structured("c", MODEL, usage_sink=sink)

        assert len(sink) == 3

    async def test_a_result_with_no_usage_publishes_nothing(self):
        data = raw("text_only")
        data["usage"] = None
        provider, _ = make_provider(type(load("text_only")).model_validate(data))
        sink: list[Usage] = []

        await provider.generate("a", MODEL, usage_sink=sink)

        assert sink == []


@pytest.mark.asyncio
class TestErrorMapping:
    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            (sdk_error(openai.RateLimitError, 429), LLMRateLimitError),
            (sdk_error(openai.InternalServerError, 500), LLMServerError),
            (sdk_error(openai.BadRequestError, 400), LLMClientError),
            (sdk_error(openai.AuthenticationError, 401), LLMClientError),
            (sdk_error(openai.NotFoundError, 404), LLMClientError),
        ],
    )
    async def test_http_errors_map_on_every_call_path(self, error, expected):
        for call in _every_call_path():
            provider, _ = make_provider(error)

            with pytest.raises(expected):
                await call(provider)

    async def test_connection_and_timeout_errors_map(self):
        import httpx

        request = httpx.Request("POST", "https://api.openai.com/v1/responses")
        for error, expected in [
            (openai.APIConnectionError(request=request), LLMConnectionError),
            (openai.APITimeoutError(request=request), LLMTimeoutError),
        ]:
            provider, _ = make_provider(error)
            with pytest.raises(expected):
                await provider.generate("hi", MODEL)

    async def test_a_failed_response_inside_a_200_is_a_neutral_error(self):
        for call in _every_call_path(stream=False):
            provider, _ = make_provider(load("failed_rate_limit"))

            with pytest.raises(LLMRateLimitError, match="rate_limit_exceeded"):
                await call(provider)


def _every_call_path(*, stream: bool = True):
    async def plain(provider):
        await provider.generate("hi", MODEL)

    async def structured(provider):
        await provider.generate_structured("hi", MODEL, tools=[WEATHER])

    async def messages(provider):
        await provider.generate_messages([Message.user("hi")], MODEL)

    async def streamed(provider):
        async for _ in provider.generate_stream("hi", MODEL):
            pass

    paths = [plain, structured, messages]
    return [*paths, streamed] if stream else paths


@pytest.mark.asyncio
class TestCircuitBreaker:
    async def test_the_breaker_is_the_chat_providers_so_the_chain_sees_it(self):
        provider, _ = make_provider(sdk_error(openai.InternalServerError, 500))

        with pytest.raises(LLMServerError):
            await provider.generate("hi", MODEL)

        stats = get_circuit_breaker("openai_provider").get_stats()
        assert stats["total_failures"] >= 1
        assert "openai_responses_provider" not in _circuit_breakers

    async def test_repeated_failures_open_it_and_the_next_call_never_leaves(self):
        breaker = get_circuit_breaker("openai_provider")
        errors = [
            sdk_error(openai.InternalServerError, 500) for _ in range(breaker.fail_max)
        ]
        provider, client = make_provider(*errors, load("text_only"))

        for _ in range(breaker.fail_max):
            with pytest.raises(LLMServerError):
                await provider.generate_messages([Message.user("hi")], MODEL)

        assert breaker.state == CircuitState.OPEN
        calls_before = client.responses.create.call_count
        with pytest.raises(CircuitBreakerError):
            await provider.generate_messages([Message.user("hi")], MODEL)
        assert client.responses.create.call_count == calls_before

    async def test_a_rejected_request_does_not_count_against_it(self):
        breaker = get_circuit_breaker("openai_provider")
        errors = [
            sdk_error(openai.BadRequestError, 400) for _ in range(breaker.fail_max + 2)
        ]
        provider, _ = make_provider(*errors)

        for _ in errors:
            with pytest.raises(LLMClientError):
                await provider.generate("hi", MODEL)

        assert breaker.state == CircuitState.CLOSED

    async def test_a_failed_response_counts_like_the_http_error_it_stands_for(self):
        provider, _ = make_provider(load("failed_rate_limit"))

        with pytest.raises(LLMRateLimitError):
            await provider.generate("hi", MODEL)

        assert get_circuit_breaker("openai_provider").get_stats()["total_failures"] == 1


@pytest.mark.asyncio
class TestChatCompletionsIsNeverTouched:
    async def test_no_public_call_reaches_the_chat_surface(self):
        provider, client = make_provider(
            load("text_only"), load("reasoning_function_call"), load("text_only")
        )

        await provider.generate("a", MODEL)
        await provider.generate_structured("b", MODEL, tools=[WEATHER])
        await provider.generate_messages([Message.user("c")], MODEL)

        assert client.chat.mock_calls == []
        client.chat.completions.create.assert_not_called()


@pytest.mark.asyncio
class TestNothingSensitiveIsLogged:
    async def test_neither_payloads_nor_prompts_reach_a_log_line(self):
        provider, _ = make_provider(
            load("reasoning_function_call"),
            load("incomplete_max_output_tokens"),
            load("failed_rate_limit"),
        )
        spy = MagicMock()
        modules = (
            "baselith.core.services.llm.providers.openai_responses_provider.logger",
            "baselith.core.services.llm.providers._openai_responses_stream.logger",
        )
        with patch(modules[0], spy), patch(modules[1], spy):
            await provider.generate_messages([Message.user("secret prompt")], MODEL)
            await provider.generate("secret prompt", MODEL)
            with pytest.raises(LLMRateLimitError):
                await provider.generate("secret prompt", MODEL)

        assert spy.mock_calls, "the spy must have seen the log lines it vouches for"
        logged = repr(spy.mock_calls)
        assert "gAAAAB" not in logged
        assert "secret prompt" not in logged

    async def test_the_message_turn_keeps_a_text_block_for_loops_that_read_it(self):
        provider, _ = make_provider(load("structured_output"))

        result = await provider.generate_messages([Message.user("w")], MODEL)

        texts = [b for b in result.message.content if isinstance(b, TextBlock)]
        assert [t.text for t in texts] == ['{"city":"Rome","temp_c":21}']
