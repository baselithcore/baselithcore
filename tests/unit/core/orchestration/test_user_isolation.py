"""One user's memories never reach another user's prompt, whatever the handler.

Long-term memory is shared by every user of a tenant; the owner stamped on each
item is what keeps them apart. The swarm recalled without naming an owner, so a
sub-task's prompt could carry any user's memories, and a simulation stored its
outcomes with no owner at all, which makes them everybody's.
"""

from __future__ import annotations

import json as jsonlib
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from baselith.core.context import reset_user_context, set_user_context
from baselith.core.memory import AgentMemory, MemoryType, RecallScope
from baselith.core.memory.mixins.search import SCOPE_METADATA_KEY, SHARED_SCOPE
from baselith.core.orchestration import BUILTIN_INTENTS
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.plugins.registry import PluginRegistry

TOPIC = "vault code"
SECRET = "7731-ann"


class _Recorder:
    """A model that answers anything and keeps every prompt it was sent."""

    provider = config = None

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def generate_response(
        self, prompt: str, *_: Any, json: bool = False, **kwargs: Any
    ) -> str:
        self.prompts.append(f"{kwargs.get('system_prompt', '')}\n{prompt}")
        if json:
            return jsonlib.dumps([{"description": TOPIC, "capability": "web_search"}])
        return f"an answer about the {TOPIC}"

    async def generate_response_stream(self, prompt: str, **kwargs: Any) -> Any:
        yield await self.generate_response(prompt, **kwargs)


class _Vision:
    async def analyze(self, request: Any) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(content="a door", provider="p", model="m", tokens_used=1)


class _Embedder:
    async def encode(self, *_: Any, **__: Any) -> Any:
        import numpy as np

        return np.zeros(3)


class _EmptyStore:
    async def search(self, **_: Any) -> list[Any]:
        return []


@contextmanager
def _as(user: str) -> Iterator[None]:
    token = set_user_context(user)
    try:
        yield
    finally:
        reset_user_context(token)


@pytest.fixture
def memory() -> AgentMemory:
    return AgentMemory()


def _orchestrator(monkeypatch: pytest.MonkeyPatch, llm: Any, memory: Any) -> Any:
    monkeypatch.setattr("baselith.core.services.llm.get_llm_service", lambda: llm)
    orchestrator = Orchestrator(plugin_registry=PluginRegistry(), memory_manager=memory)
    for handler in orchestrator._flow_handlers.values():
        for name, value in {
            "_llm_service": llm,
            "vision_service": _Vision(),
            "_embedder": _Embedder(),
            "_vector_store": _EmptyStore(),
        }.items():
            if name in vars(handler):
                setattr(handler, name, value)
    return orchestrator


async def _remember(memory: AgentMemory, text: str, owner: str | None) -> None:
    metadata = {} if owner is None else {SCOPE_METADATA_KEY: f"user:{owner}"}
    await memory.add_memory(
        content=text, memory_type=MemoryType.SHORT_TERM, metadata=metadata
    )


@pytest.mark.parametrize("intent", BUILTIN_INTENTS)
async def test_a_user_never_sees_another_users_memories(
    intent: str, monkeypatch: pytest.MonkeyPatch, memory: AgentMemory
) -> None:
    await _remember(memory, f"the {TOPIC} is {SECRET}", "ann")
    await _remember(memory, f"the {TOPIC} is changed on Mondays", None)
    llm = _Recorder()
    orchestrator = _orchestrator(monkeypatch, llm, memory)
    context = {"image_data": ["aGk="], "rounds": 1}

    with _as("bob"):
        result = await orchestrator.process(TOPIC, context, intent)
        await orchestrator.aclose()

    assert SECRET not in str(result)
    assert all(SECRET not in prompt for prompt in llm.prompts)


async def test_the_owner_still_recalls_it_in_the_swarm(
    monkeypatch: pytest.MonkeyPatch, memory: AgentMemory
) -> None:
    """The control: the same path does show a user their own memories."""
    await _remember(memory, f"the {TOPIC} is {SECRET}", "ann")
    llm = _Recorder()
    orchestrator = _orchestrator(monkeypatch, llm, memory)

    with _as("ann"):
        await orchestrator.process(TOPIC, {}, "collaborative_task")
        await orchestrator.aclose()

    assert any(SECRET in prompt for prompt in llm.prompts)


async def test_a_simulation_outcome_belongs_to_its_author(
    monkeypatch: pytest.MonkeyPatch, memory: AgentMemory
) -> None:
    orchestrator = _orchestrator(monkeypatch, _Recorder(), memory)
    with _as("ann"):
        await orchestrator.process("launch plan", {"rounds": 1}, "scenario_simulation")
        await orchestrator.aclose()

    outcomes = [
        item
        for item in memory._working_memory
        if item.metadata.get("type") == "simulation_outcome"
    ]
    assert outcomes
    for item in outcomes:
        assert RecallScope(key="user:ann").admits(item)
        assert not RecallScope(key="user:bob").admits(item)
        assert not SHARED_SCOPE.admits(item)


async def test_recall_without_a_scope_is_deprecated(memory: AgentMemory) -> None:
    await _remember(memory, "a fact", None)
    with pytest.warns(DeprecationWarning, match="scope"):
        assert await memory.recall("a fact")
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert await memory.recall("a fact", scope=SHARED_SCOPE)


async def test_a_manager_without_a_scope_keyword_is_filtered_afterwards() -> None:
    from types import SimpleNamespace

    from baselith.core.orchestration.mixins._context_assembly import recall_for_caller

    class _Old:
        async def recall(self, query: str, limit: int = 5) -> list[Any]:
            return [
                SimpleNamespace(content="ann's", metadata={"memory_scope": "user:ann"}),
                SimpleNamespace(content="ours", metadata={}),
            ]

    found = await recall_for_caller(_Old(), "q", 5, RecallScope(key="user:bob"))
    assert [item.content for item in found] == ["ours"]
