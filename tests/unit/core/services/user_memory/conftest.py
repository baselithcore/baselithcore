"""Shared pieces: the feature switched on, a person asking, a scripted model."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from baselith.core.auth.principal import AgentPrincipal, acting_as
from baselith.core.config.memory import UserMemoryConfig
from baselith.core.config.overrides import override_config
from baselith.core.context import reset_tenant_context, set_tenant_context
from baselith.core.services.user_memory import service as service_module
from baselith.core.services.user_memory.service import UserMemoryService
from baselith.core.services.user_memory.store import InMemoryUserMemoryStore


def settings(**values: Any) -> UserMemoryConfig:
    """The feature on, in memory, with ``values`` by their environment name."""
    return UserMemoryConfig(
        **{"USER_MEMORY_ENABLED": True, "USER_MEMORY_BACKEND": "memory", **values}
    )


class Model:
    """Answers every call with the scripted objects, in turn; keeps the prompts."""

    def __init__(self, *answers: dict[str, Any] | Exception) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.models: list[str | None] = []

    async def generate_response(self, prompt: str, **kwargs: Any) -> str:
        self.prompts.append(str(prompt))
        self.models.append(kwargs.get("model"))
        answer = self.answers.pop(0) if self.answers else {}
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer)


def signed_in(user_id: str, *, person: bool = True) -> Any:
    """Run as ``user_id``, the way the request's authentication binds it."""
    return acting_as(AgentPrincipal(user_id=user_id, tenant_id="acme", person=person))


def fact(
    text: str, quote: str, topic: str = "work", replaces: int = 0
) -> dict[str, Any]:
    return {"fact": text, "quote": quote, "topic": topic, "replaces": replaces}


@pytest.fixture(autouse=True)
def _scripted_calls(monkeypatch) -> None:
    """Only the call itself is faked: the answer goes through the real validation."""
    from baselith.core.services.llm import structured
    from baselith.core.services.llm.tool_calling import LLMResult

    async def generate(service: Model, prompt: str, **kwargs: Any) -> LLMResult:
        return LLMResult(
            text=await service.generate_response(prompt, **kwargs), native=True
        )

    monkeypatch.setattr(structured, "generate_structured", generate)


@pytest.fixture
def ann() -> Iterator[str]:
    """A signed-in person of tenant ``acme``."""
    tenant = set_tenant_context("acme")
    with signed_in("ann"):
        yield "ann"
    reset_tenant_context(tenant)


@pytest.fixture
def model() -> Model:
    return Model()


@pytest.fixture
async def service(ann, model, monkeypatch) -> Any:
    """The process-wide service, on for ``acme``, with a scripted model."""
    with override_config(settings()):
        made = UserMemoryService(store=InMemoryUserMemoryStore(), llm_service=model)
        monkeypatch.setattr(service_module, "_service", made)
        await made.set_tenant_enabled(True, by="admin")
        yield made
