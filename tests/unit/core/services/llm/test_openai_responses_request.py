"""The keyword arguments the Responses provider sends to ``responses.create``.

Asserts the exact request shape for each documented difference from Chat
Completions, and validates a full request against the SDK's own
``ResponseCreateParamsNonStreaming`` TypedDict so a field the SDK would not
accept is caught without a network.
"""

from __future__ import annotations

import pytest
from openai.types.responses.response_create_params import (
    ResponseCreateParamsNonStreaming,
)
from pydantic import TypeAdapter

from baselith.core.services.llm._message_types import Message
from baselith.core.services.llm.providers._openai_responses_request import (
    MIN_OUTPUT_TOKENS,
    build_request,
    effort_for,
    to_responses_tool_choice,
    to_responses_tools,
)
from baselith.core.services.llm.tool_calling import (
    LLMToolSpec,
    ResponseFormat,
    ToolChoice,
)
from tests.unit.core.services.llm.openai_responses_support import (
    MODEL,
    load,
    make_provider,
    sent,
)

pytestmark = pytest.mark.unit

TOOL = LLMToolSpec(
    name="lookup",
    description="Look it up",
    parameters={"type": "object", "properties": {"q": {"type": "string"}}},
)
STRICT_TOOL = LLMToolSpec(
    name="strict_lookup",
    description="d",
    parameters={
        "type": "object",
        "properties": {"q": {"type": "string"}},
        "required": ["q"],
        "additionalProperties": False,
    },
    strict=True,
)


def _build(**overrides):
    args = {
        "instructions": None,
        "tools": None,
        "tool_choice": None,
        "response_format": None,
        "json_mode": False,
        "kwargs": {},
        "default_effort": None,
    }
    args.update(overrides)
    return build_request([{"role": "user", "content": "hi"}], MODEL, **args)


class TestToolsAndChoice:
    def test_tools_are_flat_with_strict_always_explicit(self):
        assert to_responses_tools([TOOL, STRICT_TOOL]) == [
            {
                "type": "function",
                "name": "lookup",
                "description": "Look it up",
                "parameters": TOOL.parameters,
                "strict": False,
            },
            {
                "type": "function",
                "name": "strict_lookup",
                "description": "d",
                "parameters": STRICT_TOOL.parameters,
                "strict": True,
            },
        ]

    def test_a_schemaless_tool_gets_an_empty_object_schema(self):
        spec = LLMToolSpec(name="n", description="d", parameters={})

        assert to_responses_tools([spec])[0]["parameters"] == {"type": "object"}

    @pytest.mark.parametrize(
        ("choice", "expected"),
        [
            (ToolChoice(mode="auto"), "auto"),
            (ToolChoice(mode="any"), "required"),
            (ToolChoice(mode="none"), "none"),
            (
                ToolChoice(mode="tool", name="lookup"),
                {"type": "function", "name": "lookup"},
            ),
        ],
    )
    def test_every_tool_choice_form(self, choice, expected):
        assert to_responses_tool_choice(choice) == expected

    def test_tool_choice_defaults_to_auto_and_is_only_sent_with_tools(self):
        assert _build(tools=[TOOL])["tool_choice"] == "auto"
        assert "tool_choice" not in _build(tool_choice=ToolChoice(mode="any"))
        assert "tools" not in _build()


class TestStructuredOutput:
    def test_a_schema_becomes_text_format_json_schema(self):
        schema = {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
            "additionalProperties": False,
        }

        request = _build(
            response_format=ResponseFormat(schema=schema, name="weather", strict=True)
        )

        assert request["text"] == {
            "format": {
                "type": "json_schema",
                "name": "weather",
                "schema": schema,
                "strict": True,
            }
        }
        assert "response_format" not in request

    def test_a_defaulted_field_is_adapted_to_the_strict_dialect(self):
        request = _build(
            response_format=ResponseFormat(
                schema={
                    "type": "object",
                    "properties": {"a": {"type": "string", "default": "x"}},
                },
                name="s",
            )
        )

        schema = request["text"]["format"]["schema"]
        assert schema["required"] == ["a"]
        assert schema["additionalProperties"] is False

    def test_a_non_strict_schema_is_sent_as_it_is(self):
        schema = {"type": "object", "properties": {"a": {"type": "string"}}}

        request = _build(
            response_format=ResponseFormat(schema=schema, name="s", strict=False)
        )

        assert request["text"]["format"]["schema"] == schema
        assert request["text"]["format"]["strict"] is False

    def test_json_mode_is_json_object_and_a_schema_wins_over_it(self):
        assert _build(json_mode=True)["text"] == {"format": {"type": "json_object"}}
        both = _build(
            json_mode=True,
            response_format=ResponseFormat(schema={"type": "object"}, name="s"),
        )
        assert both["text"]["format"]["type"] == "json_schema"


class TestStatelessness:
    def test_every_request_is_stored_nowhere_and_chained_to_nothing(self):
        request = _build()

        assert request["store"] is False
        assert "previous_response_id" not in request
        assert "conversation" not in request

    def test_the_system_prompt_is_instructions(self):
        assert _build(instructions="be brief")["instructions"] == "be brief"
        assert "instructions" not in _build()


class TestOutputCap:
    def test_max_tokens_is_max_output_tokens(self):
        assert _build(kwargs={"max_tokens": 400})["max_output_tokens"] == 400

    def test_either_spelling_of_the_cap_is_read(self):
        assert _build(kwargs={"max_completion_tokens": 77})["max_output_tokens"] == 77

    def test_a_cap_below_the_api_floor_is_raised_to_it(self):
        request = _build(kwargs={"max_tokens": 5})

        assert request["max_output_tokens"] == MIN_OUTPUT_TOKENS == 16

    def test_no_cap_sends_none(self):
        assert "max_output_tokens" not in _build()


class TestEffort:
    @pytest.mark.parametrize(
        ("hint", "sent_effort"),
        [
            ("off", "none"),
            ("low", "low"),
            ("medium", "medium"),
            ("high", "high"),
            ("xhigh", "xhigh"),
            ("max", "xhigh"),
            ("minimal", "minimal"),
        ],
    )
    def test_the_per_call_hint_becomes_reasoning_effort(self, hint, sent_effort):
        request = _build(kwargs={"effort": hint})

        assert request["reasoning"] == {"effort": sent_effort}

    def test_an_effort_enum_is_read_by_value(self):
        from baselith.core.services.llm.thinking import EffortLevel

        assert effort_for({"effort": EffortLevel.HIGH}, None, MODEL) == "high"

    def test_the_hint_beats_the_provider_default(self):
        assert effort_for({"effort": "low"}, "high", MODEL) == "low"

    def test_a_caller_reasoning_effort_beats_the_hint(self):
        kwargs = {"reasoning_effort": "medium", "effort": "low"}

        assert effort_for(kwargs, "high", MODEL) == "medium"

    def test_without_a_hint_the_provider_default_applies(self):
        assert effort_for({}, "none", MODEL) == "none"
        assert effort_for({}, None, MODEL) is None
        assert "reasoning" not in _build()

    def test_an_unknown_hint_falls_back_to_the_default(self):
        assert effort_for({"effort": "turbo"}, "low", MODEL) == "low"
        assert effort_for({"effort": "turbo"}, None, MODEL) is None

    @pytest.mark.parametrize("model", ["gpt-4o", "gpt-4o-mini", "gpt-3.5-turbo"])
    def test_models_that_predate_reasoning_never_get_it(self, model):
        request = build_request(
            [], model, **{**_defaults(), "kwargs": {"effort": "high"}}
        )

        assert "reasoning" not in request
        assert "include" not in request


def _defaults():
    return {
        "instructions": None,
        "tools": None,
        "tool_choice": None,
        "response_format": None,
        "json_mode": False,
        "default_effort": "low",
    }


class TestReasoningFamilies:
    def test_encrypted_reasoning_is_requested_for_reasoning_models_only(self):
        assert _build()["include"] == ["reasoning.encrypted_content"]
        request = build_request([], "gpt-4o", **{**_defaults(), "kwargs": {}})
        assert "include" not in request

    def test_a_non_default_temperature_is_dropped_on_a_reasoning_model(self):
        assert "temperature" not in _build(kwargs={"temperature": 0.2})
        assert _build(kwargs={"temperature": 1})["temperature"] == 1

    def test_other_models_keep_their_temperature(self):
        request = build_request(
            [], "gpt-4o", **{**_defaults(), "kwargs": {"temperature": 0.2}}
        )

        assert request["temperature"] == 0.2

    def test_only_known_kwargs_are_forwarded(self):
        request = _build(
            kwargs={
                "top_p": 0.9,
                "extra_body": {"x": 1},
                "usage_sink": [],
                "allow_refusal": True,
                "betas": ["a"],
                "system": "ignored here",
                "seed": 3,
            }
        )

        assert request["top_p"] == 0.9
        assert request["extra_body"] == {"x": 1}
        for dropped in ("usage_sink", "allow_refusal", "betas", "system", "seed"):
            assert dropped not in request


class TestAgainstTheSdkTypes:
    def test_a_full_request_validates_against_the_sdk_create_params(self):
        history = [Message.user("weather in Rome?")]
        from baselith.core.services.llm.providers._openai_responses_input import (
            to_responses_input,
        )

        request = build_request(
            to_responses_input(history, MODEL),
            MODEL,
            instructions="be brief",
            tools=[TOOL, STRICT_TOOL],
            tool_choice=ToolChoice(mode="tool", name="lookup"),
            response_format=ResponseFormat(
                schema={
                    "type": "object",
                    "properties": {"a": {"type": "string"}},
                    "required": ["a"],
                    "additionalProperties": False,
                },
                name="out",
            ),
            json_mode=False,
            kwargs={"max_tokens": 300, "effort": "high", "temperature": 1},
            default_effort=None,
        )

        TypeAdapter(ResponseCreateParamsNonStreaming).validate_python(request)

    def test_a_replayed_reasoning_turn_validates_against_the_sdk_input_types(self):
        from baselith.core.services.llm._message_types import ToolResultBlock
        from baselith.core.services.llm.providers._openai_responses_input import (
            to_responses_input,
        )
        from baselith.core.services.llm.providers._openai_responses_result import (
            result_from_response,
        )

        turn = result_from_response(
            load("reasoning_function_call"), model=MODEL, fallback_prompt="x"
        ).message
        history = [
            Message.user("weather?"),
            turn,
            Message.tool_results([ToolResultBlock("call_weather", "21C")]),
        ]
        request = build_request(
            to_responses_input(history, MODEL),
            MODEL,
            **{**_defaults(), "kwargs": {}},
        )

        TypeAdapter(ResponseCreateParamsNonStreaming).validate_python(request)


@pytest.mark.asyncio
class TestSentByTheProvider:
    async def test_generate_sends_the_prompt_as_one_user_item_and_no_chat_fields(self):
        provider, client = make_provider(load("text_only"))

        await provider.generate("hello", MODEL, system="be brief", max_tokens=100)

        request = sent(client)
        assert request["input"] == [
            {"role": "user", "content": [{"type": "input_text", "text": "hello"}]}
        ]
        assert request["instructions"] == "be brief"
        assert request["max_output_tokens"] == 100
        assert request["store"] is False
        assert "messages" not in request
        assert "max_completion_tokens" not in request
        assert "stream" not in request

    async def test_json_mode_asks_for_json_in_the_input_when_the_caller_did_not(self):
        provider, client = make_provider(load("text_only"))

        await provider.generate("list cities", MODEL, json_mode=True)

        request = sent(client)
        assert request["text"] == {"format": {"type": "json_object"}}
        assert "JSON" in request["instructions"]

    async def test_json_mode_leaves_a_prompt_that_already_says_json_alone(self):
        provider, client = make_provider(load("text_only"))

        await provider.generate("answer in json", MODEL, json_mode=True)

        assert "instructions" not in sent(client)

    async def test_the_provider_default_effort_reaches_the_request(self):
        provider, client = make_provider(load("text_only"), reasoning_effort="low")

        await provider.generate("hi", MODEL)

        assert sent(client)["reasoning"] == {"effort": "low"}
