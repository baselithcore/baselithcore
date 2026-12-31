"""Anthropic structured outputs: the schema is adapted to the grammar dialect.

A Pydantic schema sent verbatim was a 400 (``For 'object' type,
'additionalProperties' must be explicitly set to false``) for any model with a
nested object, and another for any length limit.
"""

from typing import Literal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import BaseModel, Field

from baselith.core.services.llm.providers._anthropic_schema import (
    json_schema_format,
    to_anthropic_schema,
)
from tests.unit.core.services.llm.anthropic_fakes import stream_of


class Draft(BaseModel):
    kind: Literal["yes_no", "choice"]
    topic_key: str = Field(max_length=60)
    text: str = Field(min_length=3, max_length=200)
    choices: list[str] = Field(default_factory=list, max_length=6)
    score: int = Field(default=0, ge=0, le=10)
    note: str | None = None


class DraftSet(BaseModel):
    questions: list[Draft] = Field(default_factory=list, max_length=30)


def _objects(node):
    """Every object schema in ``node``, depth first."""
    if isinstance(node, dict):
        if node.get("type") == "object" or "properties" in node:
            yield node
        for value in node.values():
            yield from _objects(value)
    elif isinstance(node, list):
        for item in node:
            yield from _objects(item)


def _keys(node):
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            if key != "properties":
                yield from _keys(value)
            else:
                for sub in value.values():
                    yield from _keys(sub)
    elif isinstance(node, list):
        for item in node:
            yield from _keys(item)


def test_every_object_is_closed_including_the_nested_models():
    schema = to_anthropic_schema(DraftSet.model_json_schema())
    objects = list(_objects(schema))
    assert len(objects) == 2  # DraftSet and the Draft in $defs
    assert all(o["additionalProperties"] is False for o in objects)


def test_refused_constraints_leave_the_schema_and_reach_the_description():
    schema = to_anthropic_schema(DraftSet.model_json_schema())
    banned = {"maxLength", "minLength", "maxItems", "minimum", "maximum"}
    assert banned.isdisjoint(_keys(schema))
    draft = schema["$defs"]["Draft"]["properties"]
    assert "maxLength: 200" in draft["text"]["description"]
    assert "minLength: 3" in draft["text"]["description"]
    assert "maxItems: 6" in draft["choices"]["description"]
    assert "minimum: 0" in draft["score"]["description"]
    assert "maxItems: 30" in schema["properties"]["questions"]["description"]


def test_optional_properties_stay_optional():
    schema = to_anthropic_schema(Draft.model_json_schema())
    assert schema["required"] == ["kind", "topic_key", "text"]


def test_a_reference_stands_alone_and_one_of_becomes_any_of():
    schema = to_anthropic_schema(
        {
            "type": "object",
            "properties": {
                "a": {"$ref": "#/$defs/A", "default": "x", "title": "A"},
                "b": {"oneOf": [{"type": "string"}, {"type": "integer"}]},
            },
            "$defs": {"A": {"type": "string", "enum": ["x", "y"]}},
        }
    )
    assert schema["properties"]["a"] == {"$ref": "#/$defs/A"}
    assert "oneOf" not in schema["properties"]["b"]
    assert len(schema["properties"]["b"]["anyOf"]) == 2


def test_only_annotations_sit_beside_any_of():
    schema = to_anthropic_schema(Draft.model_json_schema())
    note = schema["properties"]["note"]
    assert set(note) <= {"anyOf", "title", "description"}
    assert "default: None" in note["description"]


def test_a_map_type_is_closed_and_says_so():
    schema = to_anthropic_schema(
        {"type": "object", "additionalProperties": {"type": "integer"}}
    )
    assert schema["additionalProperties"] is False
    assert "additionalProperties" in schema["description"]


def test_supported_keywords_survive():
    schema = to_anthropic_schema(
        {
            "type": "array",
            "minItems": 1,
            "items": {"type": "string", "format": "date", "pattern": "^a+$"},
        }
    )
    assert schema["minItems"] == 1
    assert schema["items"] == {"type": "string", "format": "date", "pattern": "^a+$"}


def test_an_unknown_format_and_a_large_min_items_are_advisory():
    schema = to_anthropic_schema(
        {"type": "array", "minItems": 3, "items": {"type": "string", "format": "ipv9"}}
    )
    assert "minItems" not in schema
    assert "format" not in schema["items"]
    assert "minItems: 3" in schema["description"]


def test_the_input_is_never_mutated():
    original = DraftSet.model_json_schema()
    snapshot = repr(original)
    to_anthropic_schema(original)
    assert repr(original) == snapshot


def test_json_schema_format_wraps_the_adapted_schema():
    fmt = json_schema_format({"type": "object", "properties": {}})
    assert fmt == {
        "type": "json_schema",
        "schema": {"type": "object", "properties": {}, "additionalProperties": False},
    }


def _provider(client):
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


def _client():
    response = MagicMock()
    block = MagicMock()
    block.type = "text"
    block.text = '{"questions": []}'
    response.content = [block]
    response.stop_reason = "end_turn"
    response.stop_details = None
    response.usage.input_tokens = 10
    response.usage.output_tokens = 5
    response.usage.cache_creation_input_tokens = 0
    response.usage.cache_read_input_tokens = 0
    client = MagicMock()
    client.messages.create = AsyncMock(return_value=response)
    client.messages.stream = stream_of(client.messages.create)
    client.beta.messages.create = AsyncMock(return_value=response)
    client.beta.messages.stream = stream_of(client.beta.messages.create)
    return client


@pytest.mark.asyncio
async def test_both_request_paths_send_the_adapted_schema():
    from baselith.core.services.llm.messages import Message
    from baselith.core.services.llm.tool_calling import ResponseFormat

    fmt = ResponseFormat(schema=DraftSet.model_json_schema(), name="DraftSet")
    expected = json_schema_format(DraftSet.model_json_schema())

    client = _client()
    provider = _provider(client)
    await provider.generate_structured(
        "hi", model="claude-sonnet-5-5", response_format=fmt
    )
    assert (
        client.messages.create.call_args.kwargs["output_config"]["format"] == expected
    )

    client = _client()
    provider = _provider(client)
    await provider.generate_messages(
        [Message.user("hi")],
        model="claude-sonnet-5-5",
        response_format=fmt,
    )
    assert (
        client.messages.create.call_args.kwargs["output_config"]["format"] == expected
    )
