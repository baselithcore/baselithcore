"""The Responses provider behind a real ``LLMService``.

The service is built from an ``LLMConfig`` the way a deployment builds it
(``LLM_OPENAI_API=responses``), only the client is fake. This is the path that
proves the per-call ``effort`` hint, the usage split and the stop-reason policy
reach the provider and come back through the funnel everything else uses.
"""

from __future__ import annotations

import pytest

from baselith.core.config.services import LLMConfig
from baselith.core.services.llm import LLMToolSpec, Message, ToolResultBlock
from baselith.core.services.llm.messages import message_from_result
from baselith.core.services.llm.providers.openai_responses_provider import (
    OpenAIResponsesProvider,
)
from baselith.core.services.llm.service import LLMService
from tests.unit.core.services.llm.openai_responses_support import (
    load,
    make_client,
    sent,
)

pytestmark = pytest.mark.unit

TOOL = LLMToolSpec(
    name="get_weather",
    description="Weather for a city",
    parameters={"type": "object", "properties": {"city": {"type": "string"}}},
)


def _service(*replies):
    config = LLMConfig(
        provider="openai",
        openai_api="responses",
        api_key="sk-test",  # gitleaks:allow (fake fixture)
        model="gpt-5",
    )
    service = LLMService(config=config, enable_cache=False)
    assert isinstance(service.provider, OpenAIResponsesProvider)
    client = make_client(*replies)
    service.provider.client = client  # type: ignore[attr-defined]
    return service, client


@pytest.mark.asyncio
class TestThroughTheService:
    async def test_the_effort_hint_reaches_reasoning_effort_on_every_text_path(self):
        service, client = _service(
            load("reasoning_function_call"), load("text_only"), load("text_only")
        )

        await service.generate_messages(
            [Message.user("w?")], tools=[TOOL], effort="high"
        )
        assert sent(client, 0)["reasoning"] == {"effort": "high"}

        text = await service.generate_response("capital of France?", effort="low")
        assert text == "Paris is the capital of France."
        assert sent(client, 1)["reasoning"] == {"effort": "low"}

        await service.generate_response("again", effort="off")
        assert sent(client, 2)["reasoning"] == {"effort": "none"}

    async def test_a_tool_loop_replays_the_turn_the_service_returned(self):
        service, client = _service(load("reasoning_function_call"), load("text_only"))
        history = [Message.user("weather in Rome?")]

        first = await service.generate_messages(history, tools=[TOOL])

        assert first.stop_reason == "tool_use"
        assert first.usage.cache_read_tokens == 100
        history.append(message_from_result(first))
        history.append(
            Message.tool_results(
                [ToolResultBlock(tool_use_id=first.tool_calls[0].id, content="21C")]
            )
        )
        second = await service.generate_messages(history, tools=[TOOL])

        assert second.text == "Paris is the capital of France."
        items = sent(client, 1)["input"]
        assert [i.get("type") or i["role"] for i in items] == [
            "user",
            "reasoning",
            "function_call",
            "function_call_output",
        ]
        assert items[1]["encrypted_content"] == "gAAAAB-opaque-reasoning-blob-1"
        assert client.chat.mock_calls == []

    async def test_a_truncated_turn_is_flagged_by_the_shared_stop_reason_policy(self):
        service, _ = _service(load("incomplete_max_output_tokens"))

        result = await service.generate_messages([Message.user("hi")])

        assert result.stop_reason == "max_tokens"
        assert result.truncated is True
