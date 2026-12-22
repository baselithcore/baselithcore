"""Anthropic answers that open with a ``thinking`` block, and the room they need."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from baselith.core.services.vision._anthropic import (
    THINKING_HEADROOM_TOKENS,
    answer_text,
    output_limits,
)
from baselith.core.services.vision.media_models import DocumentContent
from baselith.core.services.vision.models import (
    ImageContent,
    VisionProvider,
    VisionRequest,
)
from baselith.core.services.vision.service import VisionService

_THINKING = {"type": "thinking", "thinking": "", "signature": "sig"}


def _service(model: str) -> VisionService:
    service = VisionService(
        default_provider=VisionProvider.ANTHROPIC, anthropic_api_key="fake-key"
    )
    service.models[VisionProvider.ANTHROPIC] = model
    return service


def _client(body: dict) -> AsyncMock:
    response = MagicMock()
    response.json.return_value = body
    client = AsyncMock()
    client.post.return_value = response
    return client


def test_the_text_is_read_past_a_thinking_block() -> None:
    data = {"content": [_THINKING, {"type": "text", "text": "press #4"}]}
    assert answer_text(data) == "press #4"


def test_text_blocks_are_joined() -> None:
    data = {"content": [{"type": "text", "text": "a"}, _THINKING, {"text": "b"}]}
    assert answer_text(data) == "ab"


@pytest.mark.parametrize("content", [[], None, [_THINKING]])
def test_an_answer_without_text_names_the_stop_reason(content: object) -> None:
    with pytest.raises(ValueError, match="stop_reason=max_tokens"):
        answer_text({"content": content, "stop_reason": "max_tokens"})


def test_a_thinking_family_gets_room_on_top_of_the_cap() -> None:
    assert output_limits("claude-sonnet-5-5", 500, "low") == {
        "max_tokens": 500 + THINKING_HEADROOM_TOKENS,
        "output_config": {"effort": "low"},
    }


def test_no_effort_asked_sends_none() -> None:
    assert "output_config" not in output_limits("claude-sonnet-5-5", 500)


def test_an_older_family_is_asked_exactly_what_the_caller_asked() -> None:
    assert output_limits("claude-haiku-4-5", 500, "low") == {"max_tokens": 500}


@pytest.mark.asyncio
async def test_an_image_answer_that_thought_first() -> None:
    client = _client({"content": [_THINKING, {"type": "text", "text": "done"}]})
    with patch("httpx.AsyncClient", return_value=client):
        response = await _service("claude-sonnet-5-5").analyze(
            VisionRequest(
                prompt="x",
                images=[ImageContent.from_base64("aGk=")],
                max_tokens=500,
                effort="low",
            )
        )
    assert response.content == "done"
    sent = client.post.call_args.kwargs["json"]
    assert sent["max_tokens"] == 500 + THINKING_HEADROOM_TOKENS
    assert sent["output_config"] == {"effort": "low"}


@pytest.mark.asyncio
async def test_a_document_answer_that_thought_first() -> None:
    client = _client({"content": [_THINKING, {"type": "text", "text": "a bill"}]})
    with patch("httpx.AsyncClient", return_value=client):
        answer = await _service("claude-sonnet-5-5").analyze_document(
            DocumentContent.from_bytes(b"%PDF-1.7 x", "application/pdf"), "what?"
        )
    assert answer == "a bill"
