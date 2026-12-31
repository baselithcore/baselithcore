"""Chat long-term memory persists, and is owned by the caller.

The orchestrator used to write each exchange as two ``SHORT_TERM`` items, so
nothing reached the persistent provider, and the in-process buffer that held
them was shared by every user of a tenant — recall and ``recent_history``
handed one user's turns to the next.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

from baselith.core.auth.principal import AgentPrincipal, acting_as
from baselith.core.context import reset_user_context, set_user_context
from baselith.core.memory.manager import AgentMemory
from baselith.core.memory.mixins.search import SCOPE_METADATA_KEY
from baselith.core.memory.types import MemoryItem, MemoryType
from baselith.core.orchestration.limits import LoopBudget
from baselith.core.orchestration.mixins._context_assembly import (
    inject_memory_context,
    resolve_memory_scope,
)
from baselith.core.orchestration.mixins._memory_write import (
    drain_memory_writes,
    schedule_memory_write,
)


@contextmanager
def as_user(user_id: str) -> Iterator[None]:
    token = set_user_context(user_id)
    try:
        yield
    finally:
        reset_user_context(token)


class _RecordingMemory:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def remember(
        self,
        content: str,
        memory_type: MemoryType = MemoryType.SHORT_TERM,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.calls.append(
            {"content": content, "memory_type": memory_type, "metadata": metadata}
        )


async def _write(memory: Any, context: dict[str, Any] | None = None) -> None:
    owner = SimpleNamespace(memory_manager=memory)
    schedule_memory_write(owner, "what is my name?", "Alice.", "qa_docs", context)
    await drain_memory_writes(owner, timeout=2.0)


def test_scope_prefers_the_user_then_the_principal_then_the_conversation():
    with as_user("alice"):
        assert resolve_memory_scope({"conversation_id": "c1"}).key == "user:alice"
    with acting_as(AgentPrincipal(user_id="bob")):
        assert resolve_memory_scope(None).key == "user:bob"
    assert resolve_memory_scope({"conversation_id": "c1"}).key == "conversation:c1"
    assert resolve_memory_scope({}).key is None


async def test_exchange_is_one_episodic_item_carrying_owner_and_conversation():
    memory = _RecordingMemory()
    with as_user("alice"):
        await _write(memory, {"conversation_id": "c1"})

    assert len(memory.calls) == 1
    call = memory.calls[0]
    assert call["content"] == "User Query: what is my name?\nAgent Response: Alice."
    assert call["memory_type"] is MemoryType.EPISODIC
    assert call["metadata"][SCOPE_METADATA_KEY] == "user:alice"
    assert call["metadata"]["conversation_id"] == "c1"
    assert call["metadata"]["intent"] == "qa_docs"


async def test_anonymous_exchange_is_scoped_to_its_conversation():
    memory = _RecordingMemory()
    await _write(memory, {"conversation_id": "c9"})

    assert memory.calls[0]["metadata"][SCOPE_METADATA_KEY] == "conversation:c9"


async def test_anonymous_exchange_without_conversation_is_not_written():
    """The only place left would be the tenant-wide pool."""
    memory = _RecordingMemory()
    await _write(memory, None)

    assert memory.calls == []


async def test_episodic_exchange_reaches_the_provider():
    class _Provider:
        embedder = None

        def __init__(self) -> None:
            self.added: list[MemoryItem] = []

        async def add(self, item: MemoryItem) -> None:
            self.added.append(item)

    provider = _Provider()
    memory = AgentMemory(provider=provider)  # type: ignore[arg-type]
    with as_user("alice"):
        await _write(memory)

    assert len(provider.added) == 1
    assert provider.added[0].memory_type is MemoryType.EPISODIC
    assert provider.added[0].metadata[SCOPE_METADATA_KEY] == "user:alice"


async def test_one_user_recall_and_history_never_carry_another_users_turns():
    """End to end on a real ``AgentMemory`` without a provider (in-process)."""
    memory = AgentMemory()
    orchestrator = SimpleNamespace(memory_manager=memory)
    owner = SimpleNamespace(memory_manager=memory)
    with as_user("alice"):
        schedule_memory_write(owner, "my secret is 42", "noted", "qa_docs", {})
    await drain_memory_writes(owner, timeout=2.0)

    context: dict[str, Any] = {}
    with as_user("bob"):
        await inject_memory_context(orchestrator, "secret", context, LoopBudget())
    assert "42" not in context["memory_context"]
    assert "42" not in context["recent_history"]

    context = {}
    with as_user("alice"):
        await inject_memory_context(orchestrator, "secret", context, LoopBudget())
    assert "42" in context["recent_history"]


async def test_orchestrator_hook_forwards_the_request_context():
    """The orchestrator's write hook must hand the request context through,
    or every anonymous chat exchange loses its conversation and is skipped."""
    from baselith.core.orchestration.mixins.execution import ExecutionMixin

    memory = _RecordingMemory()
    owner = SimpleNamespace(memory_manager=memory)
    ExecutionMixin._schedule_memory_write(
        owner,  # type: ignore[arg-type]
        "what is my name?",
        "Alice.",
        "qa_docs",
        {"conversation_id": "c7"},
    )
    await drain_memory_writes(owner, timeout=2.0)

    assert memory.calls[0]["metadata"][SCOPE_METADATA_KEY] == "conversation:c7"
