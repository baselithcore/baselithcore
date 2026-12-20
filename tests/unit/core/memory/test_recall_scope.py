"""Owner-scoped recall: one user's memories never reach another user's prompt.

``AgentMemory``'s working buffer and its provider are shared by every caller
of a tenant. Items written for an owner carry ``memory_scope``; a recall or a
context render given a :class:`RecallScope` admits that owner's items plus
unscoped (shared) ones, and nothing else.
"""

from __future__ import annotations

from typing import Any

from baselith.core.memory.manager import AgentMemory
from baselith.core.memory.mixins.search import SCOPE_METADATA_KEY, RecallScope
from baselith.core.memory.types import MemoryItem, MemoryType

ALICE = RecallScope(key="user:alice")
BOB = RecallScope(key="user:bob")
NOBODY = RecallScope(key=None)


def _item(content: str, owner: str | None, score: float = 0.9) -> MemoryItem:
    metadata: dict[str, Any] = {}
    if owner is not None:
        metadata[SCOPE_METADATA_KEY] = owner
    return MemoryItem(
        content=content,
        memory_type=MemoryType.EPISODIC,
        metadata=metadata,
        score=score,
    )


class _Provider:
    """A shared store returning every item, ranked as given."""

    embedder = None

    def __init__(self, items: list[MemoryItem]) -> None:
        self.items = items
        self.added: list[MemoryItem] = []
        self.limits: list[int] = []

    async def add(self, item: MemoryItem) -> None:
        self.added.append(item)

    async def search(self, query: str, **kwargs: Any) -> list[MemoryItem]:
        self.limits.append(kwargs["limit"])
        return self.items[: kwargs["limit"]]


def test_scope_admits_own_and_shared_items_only():
    assert ALICE.admits(_item("mine", "user:alice"))
    assert ALICE.admits(_item("shared lesson", None))
    assert not ALICE.admits(_item("bob's", "user:bob"))
    # A caller with no identity and no conversation sees shared items only.
    assert NOBODY.admits(_item("shared lesson", None))
    assert not NOBODY.admits(_item("alice's", "user:alice"))


async def test_working_buffer_recall_is_filtered_by_scope():
    memory = AgentMemory()
    await memory.add_memory(
        "pizza order for alice",
        MemoryType.EPISODIC,
        metadata={SCOPE_METADATA_KEY: "user:alice"},
    )
    await memory.add_memory(
        "pizza order for bob",
        MemoryType.EPISODIC,
        metadata={SCOPE_METADATA_KEY: "user:bob"},
    )

    found = await memory.recall("pizza", scope=ALICE, min_score=0.0)

    assert [m.content for m in found] == ["pizza order for alice"]


async def test_unscoped_recall_keeps_the_legacy_whole_tenant_view():
    memory = AgentMemory()
    for owner in ("user:alice", "user:bob"):
        await memory.add_memory(
            f"pizza for {owner}",
            MemoryType.EPISODIC,
            metadata={SCOPE_METADATA_KEY: owner},
        )

    found = await memory.recall("pizza", min_score=0.0)

    assert len(found) == 2


async def test_provider_recall_is_filtered_and_overfetched():
    """Other owners' neighbours must not crowd the caller's own out of the page."""
    provider = _Provider(
        [_item(f"bob {i}", "user:bob", 0.99) for i in range(5)]
        + [_item("alice", "user:alice", 0.95), _item("lesson", None, 0.9)]
    )
    memory = AgentMemory(provider=provider)  # type: ignore[arg-type]

    found = await memory.recall("q", limit=2, scope=ALICE, min_score=0.0)

    assert [m.content for m in found] == ["alice", "lesson"]
    assert provider.limits == [8]  # limit * overfetch


async def test_get_context_renders_only_the_scope_items():
    memory = AgentMemory()
    await memory.remember(
        "alice likes tea", metadata={SCOPE_METADATA_KEY: "user:alice"}
    )
    await memory.remember("bob likes coffee", metadata={SCOPE_METADATA_KEY: "user:bob"})
    await memory.remember("office opens at 9")

    rendered = memory.get_context(scope=ALICE)
    rendered_async = await memory.get_context_async(scope=ALICE)

    for text in (rendered, rendered_async):
        assert "alice likes tea" in text
        assert "office opens at 9" in text
        assert "bob" not in text
    assert memory.get_context(scope=NOBODY) == (
        "## Current Context\n- office opens at 9\n"
    )
    # No scope: the inherited whole-buffer render.
    assert "bob likes coffee" in memory.get_context()


async def test_episodic_write_reaches_the_provider_not_the_buffer():
    provider = _Provider([])
    memory = AgentMemory(provider=provider)  # type: ignore[arg-type]

    await memory.remember("exchange", MemoryType.EPISODIC)

    assert [i.content for i in provider.added] == ["exchange"]
    assert memory.working_memory_size == 0
