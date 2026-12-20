"""The chat ``AgentMemory`` gets an embedder, shared with its provider, lazily.

It used to be built with a provider and no embedder: working-memory recall
was whole-query substring match, and the provider resolved its own embedder,
so the query vector could not be shared between the two tiers.
"""

from __future__ import annotations

from typing import Any

from baselith.core.nlp.lazy import LazyEmbedder
from baselith.core.services.chat.utils import conversation


class _Provider:
    def __init__(self, embedder: Any = None) -> None:
        self.embedder = embedder


def _build(monkeypatch, provider: Any) -> Any:
    loads: list[Any] = []
    monkeypatch.setattr(
        "baselith.core.memory.providers.build_memory_provider", lambda _name: provider
    )
    monkeypatch.setattr(
        "baselith.core.nlp.models.get_embedder", lambda name=None: loads.append(name)
    )
    memory = conversation.build_chat_memory()
    assert loads == []  # nothing loaded at construction
    return memory


def test_chat_memory_gets_a_lazy_embedder_shared_with_the_provider(monkeypatch):
    provider = _Provider()
    memory = _build(monkeypatch, provider)

    assert isinstance(memory.embedder, LazyEmbedder)
    assert not memory.embedder.loaded
    assert provider.embedder is memory.embedder


def test_a_provider_embedder_already_set_is_left_alone(monkeypatch):
    own = object()
    provider = _Provider(own)
    memory = _build(monkeypatch, provider)

    assert provider.embedder is own
    assert isinstance(memory.embedder, LazyEmbedder)


def test_without_a_provider_the_buffer_still_gets_the_embedder(monkeypatch):
    memory = _build(monkeypatch, None)

    assert memory.provider is None
    assert isinstance(memory.embedder, LazyEmbedder)
