"""A hosted embedding API is booked once per paid text; a local one never is."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import numpy as np
import pytest

import baselith.core.quotas.cost_enforcement as cost_enforcement
from baselith.core.config.inference import EmbeddingConfig
from baselith.core.models.pricing import is_priced
from baselith.core.nlp import _remote
from baselith.core.nlp.models import CachedEmbedder
from baselith.core.orchestration.limits import BudgetExceededError
from baselith.core.quotas.manager import CostBudgetExceededError, QuotaWindow
from baselith.core.services.inference import EmbeddingService, InferenceError
from baselith.core.services.inference import sync_bridge as bridge_module
from baselith.core.services.inference._metering import billed_model
from baselith.core.services.llm.usage_sinks import drain_usage_sinks
from tests.unit.core.services.llm.booking_harness import booked_request

pytestmark = pytest.mark.unit

MODEL = "text-embedding-3-small"
#: What the server bills per text, and the vendor's price of it.
PER_TEXT = 1_000
PRICE = PER_TEXT * 0.02 / 1_000_000


def _config(**changes: Any) -> EmbeddingConfig:
    values: dict[str, Any] = {
        "backend": "remote",
        "url": "https://api.openai.com/v1",
        "api": "openai",
        "model": MODEL,
        "dim": 2,
        "batch_size": 2,
        "max_retries": 0,
        "backoff_base": 0,
    }
    return EmbeddingConfig(**{**values, **changes})


class _Server:
    """Counts the texts it embedded; what it bills is ``PER_TEXT`` each."""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.metered = True
        self.fail_on: str | None = None
        #: Set when a request arrives; waited for before it is answered.
        self.hold: tuple[threading.Event, threading.Event] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        inputs = body["input"] if "input" in body else body["inputs"]
        if self.fail_on in inputs:
            return httpx.Response(400, json={})
        self.texts += inputs
        if self.hold is not None:
            self.hold[0].set()
            self.hold[1].wait(5)
        if "inputs" in body:
            return httpx.Response(200, json=[[1.0, 0.0] for _ in inputs])
        answer: dict[str, Any] = {
            "model": "answered-by",
            "data": [
                {"index": i, "embedding": [1.0, 0.0]} for i, _ in enumerate(inputs)
            ],
        }
        if self.metered:
            spent = PER_TEXT * len(inputs)
            answer["usage"] = {"prompt_tokens": spent, "total_tokens": spent}
        return httpx.Response(200, json=answer)


@pytest.fixture
def server() -> _Server:
    return _Server()


@pytest.fixture
def embedder(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., CachedEmbedder]]:
    """The embedder the core uses, over the real bridge, onto *server*."""
    bridge = bridge_module.SyncInference()
    monkeypatch.setattr(bridge_module, "_bridge", bridge)

    def build(**changes: Any) -> CachedEmbedder:
        config = _config(**changes)
        monkeypatch.setattr(_remote, "get_embedding_config", lambda: config)
        monkeypatch.setattr(
            "baselith.core.config.inference.get_embedding_config", lambda: config
        )
        bridge._embedding = EmbeddingService.from_config(
            config, transport=httpx.MockTransport(server)
        )
        return CachedEmbedder(_remote.RemoteEmbeddingModel())  # type: ignore[arg-type]

    yield build
    bridge.close()


@pytest.mark.parametrize(
    ("changes", "billed"),
    [
        ({}, MODEL),
        ({"url": "http://localhost:8000/v1"}, None),
        ({"url": "http://10.0.0.7:8000/v1"}, None),
        ({"url": "http://vllm:8000/v1"}, None),
        ({"url": "https://tei.example.com", "api": "tei"}, None),
        ({"backend": "local"}, None),
        ({"url": None}, None),
    ],
)
def test_only_an_openai_style_api_on_a_public_host_is_paid(
    changes: dict[str, Any], billed: str | None
) -> None:
    assert billed_model(_config(**changes)) == billed


async def test_batches_are_booked_together_and_cached_texts_never(
    server: _Server, embedder: Callable[..., CachedEmbedder]
) -> None:
    model = embedder()
    async with booked_request() as books:
        await model.encode(["a", "b", "c", "d", "e"])

        assert books.checked == [MODEL]
        assert books.ledger == [pytest.approx(5 * PRICE)]
        assert books.budget.cost_usd == pytest.approx(5 * PRICE)
        assert books.budget.tokens == 5 * PER_TEXT
        # One report under the model: a lone prompt report would be paired
        # with the next call's answer.
        assert books.tokens == [(5 * PER_TEXT, MODEL)]
        (report,) = books.reports
        assert (report.model, report.response_model) == (MODEL, "answered-by")
        span = books.span(f"embeddings {MODEL}")
        assert span["gen_ai.usage.input_tokens"] == 5 * PER_TEXT
        assert span["gen_ai.response.model"] == "answered-by"
        assert span["gen_ai.provider.name"] == "openai"

        await model.encode(["a", "b", "c", "d", "e"])
        assert len(books.checked) == len(books.ledger) == len(books.reports) == 1

        await model.encode(["a", "new"])
        assert books.ledger[1:] == [pytest.approx(PRICE)]
    assert sorted(server.texts) == ["a", "b", "c", "d", "e", "new"]


async def test_callers_waiting_for_one_text_pay_for_it_once(
    server: _Server, embedder: Callable[..., CachedEmbedder]
) -> None:
    model = embedder()
    async with booked_request() as books:
        await asyncio.gather(*(model.encode_query("same") for _ in range(5)))

    assert server.texts == ["same"]
    assert books.ledger == [pytest.approx(PRICE)]


@pytest.mark.parametrize(
    "changes",
    [{"url": "http://vllm:8000/v1"}, {"url": "http://tei:80", "api": "tei"}],
)
async def test_an_embedder_of_our_own_is_not_booked(
    changes: dict[str, Any], embedder: Callable[..., CachedEmbedder]
) -> None:
    async with booked_request(budget_usd=0.0) as books:
        await embedder(**changes).encode(["a", "b", "c"])

    assert books.checked == books.ledger == books.reports == books.tokens == []
    assert books.budget.cost_usd == books.budget.tokens == 0


async def test_a_tenant_with_no_budget_left_gets_cached_vectors_only(
    server: _Server, embedder: Callable[..., CachedEmbedder]
) -> None:
    model = embedder()
    async with booked_request() as books:
        await model.encode(["a", "b"])
        books.refusal = CostBudgetExceededError("t", QuotaWindow.DAILY, 1.0, 1.0)

        await model.encode(["a", "b"])
        with pytest.raises(CostBudgetExceededError):
            await model.encode(["a", "c"])

    assert server.texts == ["a", "b"]


async def test_the_vectors_that_end_a_run_are_kept(
    server: _Server, embedder: Callable[..., CachedEmbedder]
) -> None:
    model = embedder()
    async with booked_request(budget_usd=PRICE / 2) as books:
        with pytest.raises(BudgetExceededError):
            await model.encode("a")
        assert books.ledger == [pytest.approx(PRICE)]

    async with booked_request(budget_usd=PRICE / 2) as books:
        vector = await model.encode("a")
    assert np.allclose(vector, [1.0, 0.0])
    assert books.ledger == []


async def test_batches_done_before_a_failure_are_booked(
    server: _Server, embedder: Callable[..., CachedEmbedder]
) -> None:
    model = embedder(batch_size=1)
    server.fail_on = "bad"
    async with booked_request() as books:
        with pytest.raises(InferenceError):
            await model.encode(["a", "bad"])

    assert books.budget.tokens == PER_TEXT * len(server.texts)


async def test_a_server_that_does_not_meter_is_sized_and_marked(
    server: _Server, embedder: Callable[..., CachedEmbedder]
) -> None:
    server.metered = False
    async with booked_request() as books:
        await embedder().encode("five words of plain text")

    (report,) = books.reports
    assert report.usage.estimated
    assert report.usage.input_tokens > 0


@pytest.mark.parametrize(("policy", "rate"), [("charge", 0.13), ("zero", 0.0)])
async def test_a_model_without_a_price_costs_what_the_dearest_embedder_does(
    policy: str,
    rate: float,
    embedder: Callable[..., CachedEmbedder],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BASELITH_UNKNOWN_MODEL_COST_POLICY", policy)
    monkeypatch.setattr(cost_enforcement, "_unknown_model_cost_config", None)
    monkeypatch.setattr(cost_enforcement, "_warned_unknown_model_ids", set())
    warned: list[str] = []
    monkeypatch.setattr(
        cost_enforcement.logger,
        "warning",
        lambda event, extra: warned.append(f"{event}:{extra['model']}"),
    )
    model = embedder(model="new-embedder")
    async with booked_request() as books:
        await model.encode("a")
        await model.encode("b")

    cost = PER_TEXT * rate / 1_000_000
    assert books.ledger == [pytest.approx(cost)] * 2
    assert books.budget.cost_usd == pytest.approx(2 * cost)
    assert warned == ["unknown_model_cost:new-embedder"]
    # A ledger that prices the reports itself can tell them from text calls.
    assert [r.usage.embedding for r in books.reports] == [True, True]
    assert not is_priced(books.reports[0].model)


async def test_a_call_that_outlives_its_caller_is_booked(
    server: _Server, embedder: Callable[..., CachedEmbedder]
) -> None:
    model = embedder()
    arrived, answer = threading.Event(), threading.Event()
    server.hold = (arrived, answer)
    async with booked_request() as books:
        call = asyncio.create_task(model.encode(["a", "b"]))
        await asyncio.to_thread(arrived.wait, 5)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert books.ledger == []

        answer.set()
        await drain_usage_sinks()

        assert books.ledger == [pytest.approx(2 * PRICE)]
        assert books.budget.cost_usd == pytest.approx(2 * PRICE)


async def test_the_service_used_directly_books_itself(server: _Server) -> None:
    service = EmbeddingService.from_config(
        _config(), transport=httpx.MockTransport(server)
    )
    async with booked_request() as books:
        await service.embed_documents(["a", "b", "c"])
        await service.embed_query("q")

    assert books.checked == [MODEL, MODEL]
    assert books.ledger == [pytest.approx(3 * PRICE), pytest.approx(PRICE)]


async def test_the_blocking_bridge_used_directly_counts_for_the_run(
    embedder: Callable[..., CachedEmbedder],
) -> None:
    embedder()
    async with booked_request() as books:
        await asyncio.to_thread(
            bridge_module.get_sync_inference().embed_documents, ["a", "b", "c"]
        )

    assert books.budget.cost_usd == pytest.approx(3 * PRICE)
    assert [report.usage.input_tokens for report in books.reports] == [3 * PER_TEXT]
