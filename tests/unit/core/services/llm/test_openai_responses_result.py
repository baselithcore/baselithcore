"""Reading a Responses ``Response`` into the neutral ``LLMResult``.

Every response is built through the SDK's own ``Response.model_validate`` from
a fixture (see ``openai_responses_support``), so the attribute access the
provider performs is the one production sees.
"""

from __future__ import annotations

import pytest

from baselith.core.services.llm._message_types import (
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
)
from baselith.core.services.llm.errors import (
    LLMClientError,
    LLMRateLimitError,
    LLMServerError,
)
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.providers._openai_responses_input import CARRIER_TYPE
from baselith.core.services.llm.providers._openai_responses_result import (
    failure_for_code,
    result_from_response,
    usage_from_response,
)
from baselith.core.services.llm.usage import Usage
from tests.unit.core.services.llm.openai_responses_support import MODEL, load, raw

pytestmark = pytest.mark.unit


def _read(name: str):
    return result_from_response(load(name), model=MODEL, fallback_prompt="hello")


class TestText:
    def test_text_is_stripped_and_the_turn_ends(self):
        result = _read("text_only")

        assert result.text == "Paris is the capital of France."
        assert result.stop_reason == "end_turn"
        assert result.tool_calls == []
        assert result.native is True

    def test_the_assistant_turn_leads_with_the_carrier_then_the_text(self):
        message = _read("text_only").message

        assert message is not None
        kinds = [type(b) for b in message.content]
        assert kinds == [ThinkingBlock, TextBlock]
        assert message.text == "Paris is the capital of France."


class TestToolCalls:
    def test_function_call_arguments_are_parsed_and_the_call_id_is_the_id(self):
        result = _read("reasoning_function_call")

        assert [(c.id, c.name, c.arguments) for c in result.tool_calls] == [
            ("call_weather", "get_weather", {"city": "Rome"})
        ]
        assert result.stop_reason == "tool_use"
        assert result.text is None

    def test_parallel_calls_keep_their_order(self):
        result = _read("parallel_function_calls")

        assert [c.id for c in result.tool_calls] == ["call_a", "call_b"]
        assert [u.id for u in result.message.tool_uses] == ["call_a", "call_b"]

    def test_unparseable_arguments_keep_the_raw_string(self):
        data = raw("reasoning_function_call")
        data["output"][1]["arguments"] = "{not json"
        response = type(load("reasoning_function_call")).model_validate(data)

        result = result_from_response(response, model=MODEL, fallback_prompt="x")

        assert result.tool_calls[0].arguments == {"_raw": "{not json"}


class TestCarrier:
    def test_the_carrier_holds_every_output_item_exactly_as_returned(self):
        response = load("reasoning_function_call")
        result = result_from_response(response, model=MODEL, fallback_prompt="x")

        carrier = result.message.content[0]
        assert isinstance(carrier, ThinkingBlock)
        assert carrier.payload["type"] == CARRIER_TYPE
        assert carrier.payload["model"] == MODEL
        assert carrier.payload["items"] == raw("reasoning_function_call")["output"]

    def test_the_carrier_is_json_serialisable(self):
        import json

        carrier = _read("reasoning_function_call").message.content[0]

        assert json.loads(json.dumps(carrier.payload)) == carrier.payload

    def test_the_tool_use_blocks_sit_after_the_carrier(self):
        content = _read("reasoning_function_call").message.content

        assert isinstance(content[0], ThinkingBlock)
        assert isinstance(content[1], ToolUseBlock)
        assert content[1].input == {"city": "Rome"}


class TestStructuredOutput:
    def test_the_json_text_is_returned_after_the_reasoning_item(self):
        result = _read("structured_output")

        assert result.text == '{"city":"Rome","temp_c":21}'
        assert result.stop_reason == "end_turn"
        assert result.message.content[0].payload["items"][0]["type"] == "reasoning"


class TestPlainDicts:
    def test_a_response_given_as_a_plain_dict_reads_the_same(self):
        from_dict = result_from_response(
            raw("reasoning_function_call"), model=MODEL, fallback_prompt="x"
        )
        from_model = _read("reasoning_function_call")

        assert from_dict.tool_calls == from_model.tool_calls
        assert from_dict.usage == from_model.usage
        assert (
            from_dict.message.content[0].payload
            == from_model.message.content[0].payload
        )


class TestStopReasons:
    def test_a_refusal_part_is_a_refusal_with_its_text(self):
        result = _read("refusal")

        assert result.stop_reason == "refusal"
        assert result.stop_details == {"explanation": "I can't help with that."}
        assert result.text is None

    def test_incomplete_on_max_output_tokens_is_truncation(self):
        result = _read("incomplete_max_output_tokens")

        assert result.stop_reason == "max_tokens"
        assert result.text is None  # the cap was spent on reasoning

    def test_incomplete_on_content_filter_is_a_refusal(self):
        result = _read("incomplete_content_filter")

        assert result.stop_reason == "refusal"
        assert result.stop_details == {"explanation": "content_filter"}


class TestUsage:
    def test_cached_tokens_are_a_cache_read_and_reasoning_stays_in_output(self):
        usage = _read("reasoning_function_call").usage

        # 120 input of which 100 cached; 64 output of which 48 reasoning.
        assert usage == Usage(input_tokens=20, output_tokens=64, cache_read_tokens=100)
        assert usage.total == 184

    def test_tokens_used_is_the_metered_total(self):
        assert _read("reasoning_function_call").tokens_used == 184

    def test_uncached_usage_has_no_cache_read(self):
        usage = _read("parallel_function_calls").usage

        assert usage == Usage(input_tokens=150, output_tokens=80)

    def test_cached_tokens_never_exceed_the_input(self):
        class _Raw:
            input_tokens = 5
            output_tokens = 1

            class input_tokens_details:
                cached_tokens = 9

        usage = usage_from_response(_Raw())

        assert usage.input_tokens == 0
        assert usage.cache_read_tokens == 5

    def test_no_usage_is_empty_and_tokens_fall_back_to_an_estimate(self):
        data = raw("text_only")
        data["usage"] = None
        response = type(load("text_only")).model_validate(data)

        result = result_from_response(response, model=MODEL, fallback_prompt="hello")

        assert result.usage.is_empty
        assert result.tokens_used > 0

    def test_none_usage_is_empty(self):
        assert usage_from_response(None).is_empty


class TestFailures:
    def test_a_failed_response_raises_the_rate_limit_error(self):
        with pytest.raises(LLMRateLimitError) as caught:
            _read("failed_rate_limit")

        assert "rate_limit_exceeded" in str(caught.value)

    @pytest.mark.parametrize(
        ("code", "expected"),
        [
            ("rate_limit_exceeded", LLMRateLimitError),
            ("server_error", LLMServerError),
            ("vector_store_timeout", LLMServerError),
            ("invalid_prompt", LLMClientError),
            ("image_too_large", LLMClientError),
            ("a_code_from_the_future", LLMProviderError),
        ],
    )
    def test_error_codes_map_to_the_neutral_taxonomy(self, code, expected):
        error = failure_for_code(code, "detail")

        assert type(error) is expected

    def test_a_rejected_request_is_breaker_neutral_and_a_server_error_is_not(self):
        assert failure_for_code("invalid_prompt").breaker_neutral is True
        assert not getattr(failure_for_code("server_error"), "breaker_neutral", False)

    def test_the_provider_message_is_bounded_and_credential_masked(self):
        secret = "Bearer abcdefghijklmnopqrstuvwxyz0123456789"  # gitleaks:allow (fake fixture)
        error = failure_for_code("server_error", secret + " " + "x" * 5000)

        assert "abcdefghijklmnopqrstuvwxyz0123456789" not in str(error)
        assert len(str(error)) < 500

    @pytest.mark.parametrize("status", ["cancelled", "queued", "in_progress"])
    def test_a_response_that_never_finished_is_an_error(self, status):
        data = raw("text_only")
        data["status"] = status
        response = type(load("text_only")).model_validate(data)

        with pytest.raises(LLMProviderError, match=status):
            result_from_response(response, model=MODEL, fallback_prompt="x")
