"""A long conversation degrades; it does not lock.

Two token caps applied to one request and the lower, 10,000 tokens, won. The
replayed history has no bound of its own, so a few long answers were enough to
put every new turn over that cap. A turn that fails is not recorded, so the
window never moved on and the conversation stayed locked until its cache entry
expired.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from dotenv import dotenv_values
from fastapi import FastAPI

from baselith.core.config.app import AppConfig
from baselith.core.config.orchestration import OrchestrationConfig
from baselith.core.middleware.cost_control import CostController, CostControlMiddleware
from baselith.core.models.chat import ChatRequest
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.plugins.registry import PluginRegistry
from baselith.core.services.chat.service import ChatService, ChatServiceConfig
from baselith.core.services.chat.utils.history import (
    ChatHistoryManager,
    configured_history_limits,
)
from baselith.core.services.llm import _telemetry
from baselith.core.utils.tokens import estimate_tokens

pytestmark = pytest.mark.unit

_ANSWER = "word detail " * 1000
_TEMPLATE = Path(__file__).parents[5] / ".env.example"


class _DictCache:
    def __init__(self) -> None:
        self.store: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.store.get(key)

    async def set(self, key: str, value: Any) -> None:
        self.store[key] = value


class _Model:
    """Answers at length and reports its tokens the way the LLM funnel does."""

    provider = config = None

    def __init__(self) -> None:
        self.prompt_tokens: list[int] = []

    async def generate_response(self, prompt: str, **kwargs: Any) -> str:
        from baselith.core.orchestration.budget_context import get_active_budget

        sent = estimate_tokens(f"{kwargs.get('system_prompt', '')}{prompt}")
        self.prompt_tokens.append(sent)
        total = sent + estimate_tokens(_ANSWER)
        _telemetry.report_tokens_to_middleware(total, "m")
        budget = get_active_budget()
        assert budget is not None
        budget.record_tokens(total)
        return _ANSWER


class _Embedder:
    async def encode(self, *_: Any, **__: Any) -> Any:
        import numpy as np

        return np.zeros(3)


class _Store:
    async def search(self, **_: Any) -> list[Any]:
        document = SimpleNamespace(id="1", content="the budget is 1000", metadata={})
        return [SimpleNamespace(id="1", score=0.9, document=document)]


@pytest.fixture
def template(monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment of a deployment started from ``.env.example``."""
    for name in ("AGENT_MAX_TOKENS", "LLM_BUDGET_MAX_TOKENS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in dotenv_values(_TEMPLATE).items():
        if name.startswith(
            ("CHAT_MEMORY", "CHAT_HISTORY", "ORCHESTRATOR_", "AGENT_", "LLM_BUDGET")
        ):
            monkeypatch.setenv(name, value or "")


def _app(monkeypatch: pytest.MonkeyPatch) -> tuple[FastAPI, _Model]:
    app_config = AppConfig(_env_file=None)
    loop_config = OrchestrationConfig(_env_file=None)
    monkeypatch.setattr("baselith.core.config.get_app_config", lambda: app_config)
    monkeypatch.setattr(
        "baselith.core.config.orchestration.get_orchestration_config",
        lambda: loop_config,
    )
    controller = CostController(
        enabled=app_config.cost_control_enabled,
        agent_max_tokens=app_config.agent_max_tokens,
    )
    monkeypatch.setattr(_telemetry, "cost_controller", controller)
    model = _Model()
    monkeypatch.setattr("baselith.core.services.llm.get_llm_service", lambda: model)
    orchestrator = Orchestrator(plugin_registry=PluginRegistry())
    handler = orchestrator._flow_handlers["qa_docs"]
    handler._llm_service, handler._embedder = model, _Embedder()
    handler._vector_store = _Store()
    service = ChatService(
        config=ChatServiceConfig(history_enabled=True),
        history_manager=ChatHistoryManager(
            _DictCache(),
            max_turns=app_config.chat_memory_max_turns,
            **configured_history_limits(),
        ),
    )
    service._agent = orchestrator

    app = FastAPI()
    app.add_middleware(CostControlMiddleware, controller=controller)

    @app.post("/chat")
    async def _chat(request: ChatRequest) -> Any:
        return await service.handle_chat_async(request)

    return app, model


async def _converse(app: FastAPI, turns: int) -> list[dict[str, Any]]:
    out = []
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        for turn in range(turns):
            response = await client.post(
                "/chat",
                json={
                    "query": f"budget question {turn}",
                    "conversation_id": "c1",
                    "rag_only": True,
                },
            )
            assert response.status_code == 200
            out.append(response.json())
    return out


async def test_thirty_long_turns_on_the_template_configuration(
    template: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert estimate_tokens(_ANSWER) >= 2000
    app, model = _app(monkeypatch)

    answers = await _converse(app, 30)

    assert [turn for turn, body in enumerate(answers) if body["error"]] == []
    # The window is full and the prompt stopped growing.
    assert max(model.prompt_tokens) <= model.prompt_tokens[12] * 1.05


async def test_an_explicit_low_cap_shortens_the_history_instead_of_locking(
    template: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deployment that kept the old 10,000 tokens keeps its cap, and its chat."""
    monkeypatch.setenv("AGENT_MAX_TOKENS", "10000")
    app, model = _app(monkeypatch)

    answers = await _converse(app, 15)

    assert [turn for turn, body in enumerate(answers) if body["error"]] == []
    assert max(model.prompt_tokens) < 10_000


async def test_a_breached_cap_is_named_as_a_budget_failure(
    template: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_MAX_TOKENS", "500")
    app, _ = _app(monkeypatch)
    (body,) = await _converse(app, 1)
    assert body["error"] is True and body["error_code"] == "budget_exceeded"
    assert "500" not in body["answer"]
