"""An image, document or audio call is paid for, so it is booked like text."""

from __future__ import annotations

import base64
from typing import Any

import httpx
import pytest

from baselith.core.models.pricing import ModelPrice, get_price
from baselith.core.orchestration.limits import BudgetExceededError
from baselith.core.quotas.manager import CostBudgetExceededError, QuotaWindow
from baselith.core.services.llm.errors import LLMRefusalError
from baselith.core.services.vision.backends import VisionTruncatedError
from baselith.core.services.vision.media_models import AudioContent, DocumentContent
from baselith.core.services.vision.models import (
    ImageContent,
    VisionProvider,
    VisionRequest,
    VisionResponse,
)
from baselith.core.services.vision.service import VisionService
from tests.unit.core.services.llm.booking_harness import booked_request

pytestmark = pytest.mark.unit

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 64).decode()
MODELS = {
    VisionProvider.OPENAI: "gpt-4o",
    VisionProvider.ANTHROPIC: "claude-sonnet-5",
    VisionProvider.GOOGLE: "gemini-3.8-flash",
    VisionProvider.OLLAMA: "llava",
}


def _openai(finish: str) -> dict[str, Any]:
    return {
        "id": "x",
        "object": "chat.completion",
        "created": 1,
        "model": "answered-by",
        "choices": [
            {
                "index": 0,
                "finish_reason": {"cut": "length", "refused": "content_filter"}.get(
                    finish, "stop"
                ),
                "message": {"role": "assistant", "content": "a cat"},
            }
        ],
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 50,
            "total_tokens": 1050,
        },
    }


def _anthropic(finish: str) -> dict[str, Any]:
    return {
        "model": "answered-by",
        "content": [{"type": "text", "text": "a cat"}],
        "stop_reason": {"cut": "max_tokens", "refused": "refusal"}.get(
            finish, "end_turn"
        ),
        "usage": {"input_tokens": 1000, "output_tokens": 50},
    }


def _google(finish: str) -> dict[str, Any]:
    return {
        "modelVersion": "answered-by",
        "candidates": [
            {
                "content": {"parts": [{"text": "a cat"}]},
                "finishReason": {"cut": "MAX_TOKENS", "refused": "SAFETY"}.get(
                    finish, "STOP"
                ),
            }
        ],
        # Thinking is billed as output and is not part of the answer's count.
        "usageMetadata": {
            "promptTokenCount": 1000,
            "candidatesTokenCount": 20,
            "thoughtsTokenCount": 30,
            "totalTokenCount": 1050,
        },
    }


def _ollama(_: str) -> dict[str, Any]:
    return {
        "model": "answered-by",
        "response": "a cat",
        "prompt_eval_count": 1000,
        "eval_count": 50,
    }


ANSWERS = {
    VisionProvider.OPENAI: _openai,
    VisionProvider.ANTHROPIC: _anthropic,
    VisionProvider.GOOGLE: _google,
    VisionProvider.OLLAMA: _ollama,
}
PAID = [VisionProvider.OPENAI, VisionProvider.ANTHROPIC, VisionProvider.GOOGLE]


def _service(
    provider: VisionProvider, finish: str = "", **body: Any
) -> tuple[VisionService, list[httpx.Request]]:
    """A service whose provider answers as *finish*, and the requests it gets."""
    from openai import AsyncOpenAI

    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={**ANSWERS[provider](finish), **body})

    service = VisionService(
        openai_api_key="k", anthropic_api_key="k", google_api_key="k"
    )
    service.models = dict(MODELS)
    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    service._http_client = client
    service._openai_client = AsyncOpenAI(api_key="test-key", http_client=client)
    return service, sent


async def _analyze(service: VisionService, provider: VisionProvider) -> VisionResponse:
    request = VisionRequest("what is it", [ImageContent.from_base64(PNG)])
    request.provider = provider
    return await service.analyze(request)


@pytest.mark.parametrize("provider", PAID)
async def test_an_image_call_is_on_every_ledger_once(provider: VisionProvider) -> None:
    service, _ = _service(provider)
    model = MODELS[provider]
    price: ModelPrice = get_price(model)
    cost = price.estimate(1000, 50)

    async with booked_request() as books:
        response = await _analyze(service, provider)

    assert books.checked == [model]
    assert books.ledger == [pytest.approx(cost)]
    assert books.budget.cost_usd == pytest.approx(cost)
    assert books.budget.tokens == 1050
    assert books.tokens == [(1000, "input"), (50, model)]
    (report,) = books.reports
    assert (report.model, report.response_model) == (model, "answered-by")
    assert (report.usage.input_tokens, report.usage.output_tokens) == (1000, 50)
    assert response.response_model == "answered-by"
    span = books.span(f"chat {model}")
    assert span["gen_ai.response.model"] == "answered-by"
    assert span["gen_ai.usage.input_tokens"] == 1000


async def test_a_local_image_model_costs_tokens_and_no_money() -> None:
    service, _ = _service(VisionProvider.OLLAMA)

    async with booked_request() as books:
        await _analyze(service, VisionProvider.OLLAMA)

    assert books.budget.cost_usd == 0
    assert books.budget.tokens == 1050
    assert books.ledger == [0]
    assert books.reports[0].model == "ollama/llava"


@pytest.mark.parametrize("provider", PAID)
@pytest.mark.parametrize(
    ("finish", "error"), [("cut", VisionTruncatedError), ("refused", LLMRefusalError)]
)
async def test_an_answer_that_is_not_returned_is_still_booked(
    provider: VisionProvider, finish: str, error: type[Exception]
) -> None:
    service, _ = _service(provider, finish)

    async with booked_request() as books:
        with pytest.raises(error):
            await _analyze(service, provider)

    assert books.budget.cost_usd > 0
    assert len(books.reports) == len(books.ledger) == 1


async def test_a_tenant_with_no_budget_left_sends_no_image() -> None:
    service, sent = _service(VisionProvider.ANTHROPIC)

    async with booked_request() as books:
        books.refusal = CostBudgetExceededError("t", QuotaWindow.DAILY, 1.0, 1.0)
        with pytest.raises(CostBudgetExceededError):
            await _analyze(service, VisionProvider.ANTHROPIC)

    assert sent == []
    assert books.reports == []


async def test_an_image_can_end_a_run_and_the_tenant_still_pays_for_it() -> None:
    service, _ = _service(VisionProvider.ANTHROPIC)

    async with booked_request(budget_usd=0.0001) as books:
        with pytest.raises(BudgetExceededError):
            await _analyze(service, VisionProvider.ANTHROPIC)

    assert len(books.ledger) == len(books.reports) == 1


async def test_a_call_the_provider_did_not_meter_is_not_guessed() -> None:
    service, _ = _service(VisionProvider.ANTHROPIC, usage={}, model=None)

    async with booked_request() as books:
        response = await _analyze(service, VisionProvider.ANTHROPIC)

    assert response.content == "a cat"
    assert response.response_model is None
    assert books.reports == [] and books.budget.cost_usd == 0


@pytest.mark.parametrize("provider", [VisionProvider.ANTHROPIC, VisionProvider.GOOGLE])
async def test_a_document_is_booked(provider: VisionProvider) -> None:
    service, _ = _service(provider)

    async with booked_request() as books:
        await service.analyze_document(
            DocumentContent(data=b"%PDF-1.4 x"), "sum it up", provider=provider
        )

    assert books.reports[0].model == MODELS[provider]
    assert books.budget.cost_usd > 0


async def test_audio_is_booked_on_the_audio_model() -> None:
    service, _ = _service(VisionProvider.OPENAI)
    wav = b"RIFF\x00\x00\x00\x00WAVEfmt " + b"\x00" * 32

    async with booked_request() as books:
        await service.analyze_audio(
            AudioContent(data=wav), "what is said", provider=VisionProvider.OPENAI
        )

    assert books.reports[0].model == service.openai_audio_model
