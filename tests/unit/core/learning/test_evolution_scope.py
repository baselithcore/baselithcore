"""Lessons the evolution service stores belong to whoever the run was for.

A low-scoring answer becomes a "Lesson Learned" (the judge's feedback) and a
high-scoring one a "Best Practice" (the first 200 characters of the answer
itself). Both used to be written with no owner, which the memory layer reads as
shared tenant knowledge: every other caller's recall and prompt context then
returned them. Across tenants the working buffer already keeps them apart; the
leak was between the users of one tenant.
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.context import set_tenant_context, set_user_context
from baselith.core.learning.evolution import EvolutionService
from baselith.core.memory.manager import AgentMemory
from baselith.core.memory.mixins.search import SCOPE_METADATA_KEY, RecallScope

pytestmark = pytest.mark.unit

_GOOD = {
    "score": 0.95,
    "intent": "qa_docs",
    "response": "alice's salary is 100k",
    "feedback": "",
}
_BAD = {"score": 0.1, "intent": "qa_docs", "feedback": "alice asked about her file"}


@pytest.fixture
def memory() -> AgentMemory:
    return AgentMemory(similarity_threshold=0.0)


@pytest.fixture
def service(memory: AgentMemory) -> EvolutionService:
    svc = EvolutionService(memory_manager=memory, enable_auto_finetuning=False)
    svc._running = True
    return svc


@pytest.fixture
def as_user() -> Any:
    """Bind a tenant (and optionally a user) in the calling test's context.

    Each async test runs in its own task, so the binding ends with the test;
    nothing needs resetting.
    """

    def bind(tenant: str, user: str | None = None) -> None:
        set_tenant_context(tenant)
        if user:
            set_user_context(user)

    return bind


async def _recalled(memory: AgentMemory, scope: RecallScope) -> list[str]:
    hits = await memory.recall("qa_docs", scope=scope, min_score=0.0)
    return [hit.content for hit in hits]


async def test_another_user_of_the_tenant_does_not_recall_the_lessons(
    service: EvolutionService, memory: AgentMemory, as_user: Any
) -> None:
    as_user("tenant-a", "alice")
    await service._on_evaluation_completed(_GOOD)
    await service._on_evaluation_completed(_BAD)

    assert len(await _recalled(memory, RecallScope(key="user:alice"))) == 2
    assert await _recalled(memory, RecallScope(key="user:bob")) == []
    assert memory.get_context(scope=RecallScope(key="user:bob")) == ""
    assert "alice" in memory.get_context(scope=RecallScope(key="user:alice"))


async def test_the_lesson_is_stamped_with_its_owner(
    service: EvolutionService, memory: AgentMemory, as_user: Any
) -> None:
    as_user("tenant-a", "alice")

    await service._on_evaluation_completed(_BAD)

    (item,) = memory._working_memory
    assert item.metadata[SCOPE_METADATA_KEY] == "user:alice"
    assert item.metadata["type"] == "lesson_learned"


async def test_another_tenant_never_sees_a_lesson(
    service: EvolutionService, memory: AgentMemory, as_user: Any
) -> None:
    as_user("tenant-a", "alice")
    await service._on_evaluation_completed(_GOOD)
    as_user("tenant-b", "alice")

    assert await _recalled(memory, RecallScope(key="user:alice")) == []
    assert memory.get_context(scope=RecallScope(key="user:alice")) == ""


async def test_the_conversation_owns_a_lesson_when_no_user_is_known(
    service: EvolutionService, memory: AgentMemory, as_user: Any
) -> None:
    as_user("tenant-a")

    await service._on_evaluation_completed({**_BAD, "conversation_id": "c-1"})

    assert await _recalled(memory, RecallScope(key="conversation:c-1")) != []
    assert await _recalled(memory, RecallScope(key="conversation:c-2")) == []


async def test_without_any_owner_the_lesson_is_stored_as_before(
    service: EvolutionService, memory: AgentMemory, as_user: Any
) -> None:
    """Single-tenant / no-identity deployments keep today's behaviour."""
    as_user("default")

    await service._on_evaluation_completed(_GOOD)
    await service._on_evaluation_completed(_BAD)

    items = list(memory._working_memory)
    assert [i.metadata["type"] for i in items] == ["best_practice", "lesson_learned"]
    assert all(SCOPE_METADATA_KEY not in i.metadata for i in items)
    # Shared: every caller, known or not, still recalls them.
    assert len(await _recalled(memory, RecallScope(key="user:bob"))) == 2
    assert len(await _recalled(memory, RecallScope(key=None))) == 2


async def test_a_middling_score_stores_nothing(
    service: EvolutionService, memory: AgentMemory, as_user: Any
) -> None:
    as_user("tenant-a", "alice")

    await service._on_evaluation_completed({**_BAD, "score": 0.6})

    assert list(memory._working_memory) == []


async def test_a_stopped_service_stores_nothing(
    service: EvolutionService, memory: AgentMemory, as_user: Any
) -> None:
    as_user("tenant-a", "alice")
    service._running = False

    await service._on_evaluation_completed(_BAD)

    assert list(memory._working_memory) == []
