"""Generating an image is a paid call: checked before, booked after."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest

from baselith.core.models.pricing import is_priced
from baselith.core.orchestration.limits import BudgetExceededError
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.images import GeneratedImage
from baselith.core.services.llm.providers._openai_images import DEFAULT_IMAGE_MODEL
from baselith.core.services.llm.providers.openai_provider import OpenAIProvider
from tests.unit.core.services.llm.booking_harness import booked_request

pytestmark = pytest.mark.unit

MODEL = DEFAULT_IMAGE_MODEL
USAGE = {
    "input_tokens": 100,
    "output_tokens": 1_000,
    "total_tokens": 1_100,
    "input_tokens_details": {"text_tokens": 100, "image_tokens": 0},
}
#: 100 text tokens at $5 and 1,000 image tokens at $30 per million.
COST = (100 * 5 + 1_000 * 30) / 1_000_000


async def _generate(
    payload: bytes = b"\x89PNG\r\n\x1a\n-x",
    model: str | None = None,
    sent: list[dict[str, Any]] | None = None,
) -> GeneratedImage:
    from openai import AsyncOpenAI

    image = {"b64_json": base64.b64encode(payload).decode()}
    answer = {"created": 1, "data": [image], "usage": USAGE}

    def respond(request: httpx.Request) -> httpx.Response:
        if sent is not None:
            sent.append(json.loads(request.content))
        return httpx.Response(200, json=answer)

    provider = OpenAIProvider(api_key="test-key")
    provider.client = AsyncOpenAI(
        api_key="test-key",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    made: GeneratedImage = await provider.generate_image("a lighthouse", model=model)
    return made


async def test_the_default_model_is_one_the_vendor_serves() -> None:
    sent: list[dict[str, Any]] = []
    async with booked_request():
        await _generate(sent=sent)
        await _generate(model="another-model", sent=sent)

    assert sent[0] == {
        "model": "gpt-image-2.5-sunburst",
        "prompt": "a lighthouse",
        "size": "1536x1024",
        "n": 1,
    }
    assert is_priced(sent[0]["model"])
    assert sent[1]["model"] == "another-model"


async def test_an_image_is_on_every_ledger_once() -> None:
    async with booked_request() as books:
        image = await _generate()

    assert books.checked == [MODEL]
    assert books.ledger == [pytest.approx(COST)]
    assert books.budget.cost_usd == pytest.approx(COST)
    assert books.budget.tokens == 1_100
    assert [report.model for report in books.reports] == [MODEL]
    assert image.usage.total == 1_100
    span = books.span(f"generate_content {MODEL}")
    assert span["gen_ai.usage.output_tokens"] == 1_000
    assert "gen_ai.response.model" not in span


async def test_an_image_that_does_not_decode_was_paid_for() -> None:
    async with booked_request() as books:
        with pytest.raises(LLMProviderError, match="not an image"):
            await _generate(b"<html>oops</html>")

    assert books.ledger == [pytest.approx(COST)]


async def test_going_over_the_run_budget_keeps_its_own_error() -> None:
    async with booked_request(budget_usd=0.001) as books:
        with pytest.raises(BudgetExceededError):
            await _generate()

    assert books.ledger == [pytest.approx(COST)]
