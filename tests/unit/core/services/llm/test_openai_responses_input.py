"""Neutral history -> Responses ``input`` items, and the replay carrier."""

from __future__ import annotations

import copy

import pytest

from baselith.core.services.llm._message_types import (
    ImageBlock,
    Message,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
)
from baselith.core.services.llm.providers._openai_responses_input import (
    CARRIER_TYPE,
    carrier_payload,
    to_responses_input,
)
from baselith.core.services.llm.providers._openai_responses_result import (
    result_from_response,
)
from tests.unit.core.services.llm.openai_responses_support import MODEL, load, raw

pytestmark = pytest.mark.unit

CALL = ToolUseBlock(id="call_weather", name="get_weather", input={"city": "Rome"})


def _assistant_turn_from_a_real_response() -> Message:
    result = result_from_response(
        load("reasoning_function_call"), model=MODEL, fallback_prompt="x"
    )
    assert result.message is not None
    return result.message


class TestUserTurns:
    def test_text_becomes_input_text_parts(self):
        items = to_responses_input([Message.user("hello")], MODEL)

        assert items == [
            {"role": "user", "content": [{"type": "input_text", "text": "hello"}]}
        ]

    def test_an_inline_image_is_a_data_url_and_a_remote_one_stays_a_url(self):
        message = Message(
            role="user",
            content=[
                TextBlock("look"),
                ImageBlock(data="Zm9v", media_type="image/png"),
                ImageBlock(url="https://example.com/a.png"),
            ],
        )

        (item,) = to_responses_input([message], MODEL)

        assert item["content"][1:] == [
            {"type": "input_image", "image_url": "data:image/png;base64,Zm9v"},
            {"type": "input_image", "image_url": "https://example.com/a.png"},
        ]

    def test_tool_results_are_function_call_outputs_keyed_by_call_id(self):
        message = Message.tool_results(
            [
                ToolResultBlock(tool_use_id="call_a", content="sunny"),
                ToolResultBlock(tool_use_id="call_b", content="noon"),
            ]
        )

        assert to_responses_input([message], MODEL) == [
            {"type": "function_call_output", "call_id": "call_a", "output": "sunny"},
            {"type": "function_call_output", "call_id": "call_b", "output": "noon"},
        ]

    def test_a_failed_tool_stays_visibly_failed(self):
        message = Message.tool_results(
            [ToolResultBlock(tool_use_id="call_a", content="timeout", is_error=True)]
        )

        (item,) = to_responses_input([message], MODEL)

        assert item["output"] == "Error: timeout"

    def test_a_note_riding_with_results_follows_them_as_its_own_turn(self):
        message = Message(
            role="user",
            content=[
                ToolResultBlock(tool_use_id="call_a", content="ok"),
                TextBlock("now summarise"),
            ],
        )

        items = to_responses_input([message], MODEL)

        assert [i.get("type") or i["role"] for i in items] == [
            "function_call_output",
            "user",
        ]


class TestAssistantReplay:
    def test_a_carrier_is_replayed_verbatim_and_replaces_the_neutral_blocks(self):
        turn = _assistant_turn_from_a_real_response()

        items = to_responses_input([Message.user("weather?"), turn], MODEL)

        assert items[1:] == raw("reasoning_function_call")["output"]
        # Not duplicated through the message's own ToolUseBlock.
        assert [i["type"] for i in items[1:]] == ["reasoning", "function_call"]

    def test_the_replayed_items_are_a_copy_not_the_stored_carrier(self):
        turn = _assistant_turn_from_a_real_response()
        stored = copy.deepcopy(turn.content[0].payload)

        items = to_responses_input([turn], MODEL)
        items[0]["encrypted_content"] = "mutated"

        assert turn.content[0].payload == stored

    def test_a_full_tool_round_trip_keeps_reasoning_next_to_its_output(self):
        history = [
            Message.user("weather in Rome?"),
            _assistant_turn_from_a_real_response(),
            Message.tool_results(
                [ToolResultBlock(tool_use_id="call_weather", content="21C")]
            ),
        ]

        items = to_responses_input(history, MODEL)

        assert [i.get("type") or i["role"] for i in items] == [
            "user",
            "reasoning",
            "function_call",
            "function_call_output",
        ]
        assert items[1]["encrypted_content"] == "gAAAAB-opaque-reasoning-blob-1"
        assert items[2]["call_id"] == items[3]["call_id"] == "call_weather"

    def test_without_a_carrier_the_turn_is_rebuilt_from_its_neutral_blocks(self):
        turn = Message(
            role="assistant", content=[TextBlock("checking"), CALL]
        )  # e.g. rebuilt from durable turns, or produced by another provider

        items = to_responses_input([turn], MODEL)

        assert items == [
            {"role": "assistant", "content": "checking"},
            {
                "type": "function_call",
                "call_id": "call_weather",
                "name": "get_weather",
                "arguments": '{"city": "Rome"}',
            },
        ]
        assert "id" not in items[1]  # an invented fc_ id is not ours to send

    def test_stripping_the_carrier_drops_the_reasoning_but_keeps_the_pairing(self):
        turn = _assistant_turn_from_a_real_response()
        stripped = Message(
            role="assistant",
            content=[b for b in turn.content if not isinstance(b, ThinkingBlock)],
        )

        items = to_responses_input([stripped], MODEL)

        assert [i["type"] for i in items] == ["function_call"]
        assert items[0]["call_id"] == "call_weather"

    def test_a_carrier_for_another_model_is_not_replayed(self):
        turn = _assistant_turn_from_a_real_response()

        items = to_responses_input([turn], "gpt-5-mini")

        assert [i["type"] for i in items] == ["function_call"]
        assert all(i["type"] != "reasoning" for i in items)

    def test_an_anthropic_thinking_block_is_ignored(self):
        turn = Message(
            role="assistant",
            content=[
                ThinkingBlock(
                    payload={"type": "thinking", "thinking": "hm", "signature": "s"}
                ),
                TextBlock("answer"),
            ],
        )

        assert to_responses_input([turn], MODEL) == [
            {"role": "assistant", "content": "answer"}
        ]

    @pytest.mark.parametrize("items", [None, [], "nope"])
    def test_a_malformed_carrier_falls_back_to_the_neutral_blocks(self, items):
        turn = Message(
            role="assistant",
            content=[
                ThinkingBlock(payload={"type": CARRIER_TYPE, "items": items}),
                TextBlock("answer"),
            ],
        )

        assert to_responses_input([turn], MODEL) == [
            {"role": "assistant", "content": "answer"}
        ]

    def test_a_carrier_without_a_recorded_model_is_replayed(self):
        payload = carrier_payload([{"type": "message", "role": "assistant"}], MODEL)
        del payload["model"]
        turn = Message(role="assistant", content=[ThinkingBlock(payload=payload)])

        assert to_responses_input([turn], MODEL) == payload["items"]

    def test_an_empty_assistant_turn_renders_nothing(self):
        assert to_responses_input([Message(role="assistant", content=[])], MODEL) == []
