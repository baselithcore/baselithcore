"""Online evaluation keeps the owner of the flow it judges.

The worker that judges a sampled flow runs outside any request. It re-bound the
tenant but not the user, and the ``EVALUATION_COMPLETED`` payload named no
conversation, so a lesson the learning service stored from it carried no owner
and was recalled for every caller of the tenant: one user's query, quoted in a
"lesson learned", reached another user's prompt. The owner now travels with the
sample and is bound again around its evaluation.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from baselith.core.config.evaluation import EvaluationConfig
from baselith.core.context import (
    get_current_user_id,
    reset_user_context,
    set_user_context,
)
from baselith.core.evaluation.online_checks import OnlineSample
from baselith.core.evaluation.online_store import InMemoryOnlineEvalStore
from baselith.core.evaluation.protocols import EvaluationResult, QualityLevel
from baselith.core.evaluation.service import EvaluationService
from baselith.core.events import EventBus, EventNames
from baselith.core.learning.evolution import EvolutionService
from baselith.core.memory.mixins.search import SCOPE_METADATA_KEY
from baselith.core.orchestration.mixins._context_assembly import resolve_memory_scope
from baselith.core.orchestration.mixins._flow_events import build_flow_completed

GOOD = "X is a widely used configuration value that controls the cache TTL."


def _flow(**kw: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "intent": "qa",
        "query": "what is x?",
        "response": GOOD,
        "success": True,
        "run_id": "run-1",
        "tenant_id": "acme",
        "context": {"conversation_id": "conv-7"},
    }
    data.update(kw)
    return data


def _judge(score: float) -> MagicMock:
    evaluator = MagicMock()
    evaluator.evaluate = AsyncMock(
        return_value=EvaluationResult(
            score=score,
            quality=QualityLevel.POOR,
            feedback="the answer ignored the question",
            aspects={"relevance": score},
        )
    )
    return evaluator


def _service(bus: EventBus, score: float = 0.1) -> EvaluationService:
    return EvaluationService(
        event_bus=bus,
        evaluator=_judge(score),
        config=EvaluationConfig(
            enabled=True,
            online_sample_rate=1.0,
            online_judge_rate=1.0,
            online_retention_days=0,
            online_fleet=False,
        ),
        store=InMemoryOnlineEvalStore(),
    )


async def _run(service: EvaluationService, flow: dict[str, Any]) -> None:
    service.start()
    await service._on_flow_completed(flow)
    assert service._queue is not None
    await asyncio.wait_for(service._queue.join(), timeout=5)
    await service.shutdown()


class TestTheSampleCarriesItsOwner:
    def test_user_and_conversation_are_read_from_the_flow(self) -> None:
        sample = OnlineSample.from_flow(
            _flow(user_id="u1"),
            intent="qa",
            query="q",
            response="r",
            run_id="run-1",
            judged=True,
        )

        assert (sample.user_id, sample.conversation_id) == ("u1", "conv-7")
        assert sample.tenant_id == "acme"

    @pytest.mark.parametrize("junk", [None, "", 5, ["u1"], True])
    def test_a_value_that_is_not_a_name_is_dropped(self, junk: Any) -> None:
        sample = OnlineSample.from_flow(
            _flow(user_id=junk, context={"conversation_id": junk}),
            intent="qa",
            query="q",
            response="r",
            run_id=None,
            judged=False,
        )

        assert sample.user_id is None and sample.conversation_id is None

    def test_the_flow_event_names_the_caller_when_one_is_bound(self) -> None:
        import time

        def payload() -> dict[str, Any]:
            return build_flow_completed(
                intent="qa",
                query="q",
                response="r",
                context={},
                start_time=time.time(),
                run_id=None,
            )

        assert "user_id" not in payload()
        token = set_user_context("u1")
        try:
            assert payload()["user_id"] == "u1"
        finally:
            reset_user_context(token)


class TestTheWorkerRunsAsTheFlowsOwner:
    async def test_subscribers_see_the_user_and_the_conversation(self) -> None:
        bus = EventBus()
        seen: list[tuple[str | None, str | None]] = []

        async def subscriber(payload: dict[str, Any]) -> None:
            seen.append((get_current_user_id(), resolve_memory_scope(payload).key))
            assert payload["conversation_id"] == "conv-7"

        bus.subscribe(EventNames.EVALUATION_COMPLETED, subscriber)
        await _run(_service(bus), _flow(user_id="u1"))

        assert seen == [("u1", "user:u1")]
        assert get_current_user_id() is None

    async def test_with_no_user_the_conversation_is_the_owner(self) -> None:
        bus = EventBus()
        keys: list[str | None] = []

        async def subscriber(payload: dict[str, Any]) -> None:
            keys.append(resolve_memory_scope(payload).key)

        bus.subscribe(EventNames.EVALUATION_COMPLETED, subscriber)
        await _run(_service(bus), _flow())

        assert keys == ["conversation:conv-7"]


class TestAStoredLessonIsNotSharedWithTheTenant:
    async def _lesson_metadata(self, flow: dict[str, Any]) -> dict[str, Any]:
        bus = EventBus()
        memory = MagicMock()
        memory.remember = AsyncMock()
        evolution = EvolutionService(
            memory_manager=memory, enable_auto_finetuning=False
        )
        evolution._running = True

        async def learn(payload: dict[str, Any]) -> None:
            await evolution._on_evaluation_completed(payload)

        bus.subscribe(EventNames.EVALUATION_COMPLETED, learn)
        await _run(_service(bus, score=0.1), flow)

        memory.remember.assert_awaited_once()
        return memory.remember.await_args.kwargs["metadata"]

    async def test_a_lesson_is_stamped_with_the_users_scope(self) -> None:
        metadata = await self._lesson_metadata(_flow(user_id="u1"))

        assert metadata["type"] == "lesson_learned"
        assert metadata[SCOPE_METADATA_KEY] == "user:u1"

    async def test_an_anonymous_conversation_is_scoped_to_it(self) -> None:
        metadata = await self._lesson_metadata(_flow())

        assert metadata[SCOPE_METADATA_KEY] == "conversation:conv-7"

    async def test_a_flow_with_no_owner_at_all_stays_shared_as_before(self) -> None:
        metadata = await self._lesson_metadata(_flow(context={}))

        assert SCOPE_METADATA_KEY not in metadata
