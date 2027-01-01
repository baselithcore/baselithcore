"""A reader that leaves closes the provider's stream, not only its own wrapper.

An ``async for`` in an async generator leaves what it iterates open when the
generator is closed: the provider went on generating, and the turn was booked
only when Python happened to collect it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.agent import Agent
from baselith.core.chat.agent_state import AgentState
from baselith.core.chat.workflow_response import ResponseGenerator
from baselith.core.orchestration.handlers.rag_stream import StandardRagStreamHandler

pytestmark = [pytest.mark.unit]


class _Model:
    """A model whose stream says when it was closed."""

    def __init__(self) -> None:
        self.closed = False

    async def generate_response_stream(self, *_: Any, **__: Any) -> AsyncIterator[str]:
        try:
            for word in ("one", "two", "three"):
                yield word
        finally:
            self.closed = True


class _Retrieval:
    def __init__(self, model: _Model) -> None:
        self.llm_service = model

    async def retrieve(self, *_: Any) -> Any:
        return [object()], "context", [{"title": "a page"}]


def _agent(model: _Model) -> AsyncIterator[str]:
    return Agent(system_prompt="Be brief.", llm_service=model).run_stream("hi")


def _rag(model: _Model) -> AsyncIterator[str]:
    handler = StandardRagStreamHandler(rag_handler=_Retrieval(model))  # type: ignore[arg-type]
    return handler.handle("hi", {})


def _workflow(model: _Model) -> AsyncIterator[str]:
    generator = ResponseGenerator(
        service=None,  # type: ignore[arg-type]
        build_prompt_fn=lambda *_, **__: "hi",
        generate_response_stream_fn=model.generate_response_stream,
    )
    state: AgentState = SimpleNamespace(  # type: ignore[assignment]
        user_query="hi", context="", history_text="", plugin_data={}
    )
    return generator.generate_answer_stream(state)


@pytest.mark.parametrize("path", [_agent, _rag, _workflow])
async def test_the_models_stream_is_closed_with_its_reader(path: Any) -> None:
    model = _Model()
    stream = path(model)
    assert await anext(stream) == "one"
    await stream.aclose()
    assert model.closed
