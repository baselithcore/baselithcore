"""A scripted stand-in for the model behind contrastive refinement.

``generate_typed`` is what every stage calls, so it is replaced where each
module looks it up. The script answers by *response model*: a test says what a
proposer, a composer, the selector and the reflector return, and reads back
the prompts each one was sent.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from baselith.core.evaluation import blind_selection
from baselith.core.optimization.refinement import stages
from baselith.core.services.llm.exceptions import LLMProviderError

Answer = dict[str, Any] | Exception
Handler = Callable[[str], Answer]


class Script:
    """Per-response-model answers, plus a record of every request."""

    def __init__(self) -> None:
        self._handlers: dict[str, Handler] = {}
        self.calls: list[tuple[str, str]] = []
        #: ``retries`` each request was made with, by response model.
        self.retries: list[tuple[str, int | None]] = []

    def on(self, model_name: str, answer: Answer | Handler) -> None:
        """Answer every request for ``model_name`` with ``answer`` (or its result)."""
        self._handlers[model_name] = answer if callable(answer) else lambda _p: answer

    def prompts(self, model_name: str) -> list[str]:
        return [prompt for name, prompt in self.calls if name == model_name]

    async def __call__(
        self, service: Any, prompt: str, response_model: type[Any], **kwargs: Any
    ) -> Any:
        name = response_model.__name__
        self.calls.append((name, prompt))
        self.retries.append((name, kwargs.get("retries")))
        handler = self._handlers.get(name)
        if handler is None:
            raise LLMProviderError(f"no scripted answer for {name}")
        answer = handler(prompt)
        if isinstance(answer, Exception):
            raise answer
        return response_model.model_validate(answer)


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch) -> Script:
    fake = Script()
    monkeypatch.setattr(stages, "generate_typed", fake)
    monkeypatch.setattr(blind_selection, "generate_typed", fake)
    return fake


@pytest.fixture
def audits(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every self-modification audit event a refinement emits."""
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "baselith.core.observability.self_modify.audit_self_modification",
        lambda event, **fields: recorded.append({"event": event, **fields}),
    )
    return recorded
