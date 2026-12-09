"""A durable crew keeps the hand-off it started with, whatever the setting becomes.

A step of a crew is keyed by a hash of its prompt. When the hand-off changes
between two passes of one run, the prompts of the later tasks differ, their keys
miss, and those tasks (and the tool effects inside them) run again. A run
therefore records the mode it started under and resumes under it; a run
recorded before this existed keeps the mode runs had then.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from baselith.core.agent import PROTECTED_HANDOFF, RAW_HANDOFF, Agent, Crew, Task
from baselith.core.agent._handoff import handoff_for_mode
from baselith.core.orchestration.checkpoint import Checkpoint, CheckpointManager
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.orchestration.tool_output import (
    UNTRUSTED_OPEN_PREFIX,
    UNTRUSTED_OUTPUT_SYSTEM_RULE,
)
from baselith.core.services.llm.tool_calling import LLMResult

pytestmark = [pytest.mark.unit]

PIN = "/crew_handoff:"


class _Crash(RuntimeError):
    """The simulated failure that ends a pass."""


def _svc(*items: Any) -> AsyncMock:
    svc = AsyncMock()
    svc.generate = AsyncMock(
        side_effect=[
            i if isinstance(i, Exception) else LLMResult(text=i) for i in items
        ]
    )
    return svc


def _prompts(svc: AsyncMock) -> list[str]:
    return [call.args[0] for call in svc.generate.await_args_list]


def _setting(monkeypatch: pytest.MonkeyPatch, mode: str, *, explicit: bool) -> None:
    """Make the deployment setting read ``mode``; ``explicit`` is 'an operator set it'."""
    from baselith.core.config import orchestration as cfg

    config = SimpleNamespace(
        crew_handoff=mode, model_fields_set={"crew_handoff"} if explicit else set()
    )
    monkeypatch.setattr(cfg, "get_orchestration_config", lambda: config)


def _crew(svc: AsyncMock, **kwargs: Any) -> Crew:
    return Crew(
        agents=[Agent(llm_service=svc)],
        tasks=[Task("a"), Task("b"), Task("c")],
        **kwargs,
    )


async def _first_pass(
    store: InMemoryCheckpointStore, run_id: str, **kwargs: Any
) -> None:
    checkpoint = Checkpoint(run_id=run_id, query="q")
    await store.save(checkpoint)
    svc = _svc("ALPHA", "BETA", _Crash("boom"))
    with pytest.raises(_Crash):
        await _crew(svc, **kwargs).run(checkpoint=CheckpointManager(store, checkpoint))


async def _resume(store: InMemoryCheckpointStore, run_id: str, svc: AsyncMock) -> Any:
    loaded = await store.load(run_id)
    assert loaded is not None
    return await _crew(svc).run(checkpoint=CheckpointManager(store, loaded))


async def _forget_the_pin(store: InMemoryCheckpointStore, run_id: str) -> None:
    """Rewrite a stored run as one recorded before the mode was recorded."""
    loaded = await store.load(run_id)
    assert loaded is not None
    loaded.steps = {k: v for k, v in loaded.steps.items() if PIN not in k}
    loaded.trajectory = [e for e in loaded.trajectory if PIN not in e["tool"]]
    await store.save(loaded)


def _pins(checkpoint: Checkpoint) -> list[Any]:
    return [s["result"] for k, s in checkpoint.steps.items() if PIN in k]


class TestAResumedRunKeepsItsMode:
    async def test_a_run_keeps_its_mode_when_the_setting_moves(self, monkeypatch):
        store = InMemoryCheckpointStore()
        _setting(monkeypatch, "protected", explicit=True)
        await _first_pass(store, "r1")

        _setting(monkeypatch, "raw", explicit=True)
        resumed = _svc("GAMMA")
        result = await _resume(store, "r1", resumed)

        assert resumed.generate.await_count == 1  # only the interrupted task ran
        assert [r.text for r in result.task_results] == ["ALPHA", "BETA", "GAMMA"]
        assert UNTRUSTED_OUTPUT_SYSTEM_RULE in _prompts(resumed)[0]

    async def test_the_mode_a_run_starts_under_is_recorded_once(self, monkeypatch):
        store = InMemoryCheckpointStore()
        _setting(monkeypatch, "protected", explicit=False)
        await _first_pass(store, "r2")
        await _resume(store, "r2", _svc("GAMMA"))

        stored = await store.load("r2")
        assert stored is not None
        assert _pins(stored) == [{"mode": "protected"}]

    async def test_an_unknown_recorded_mode_is_read_as_protected(self, monkeypatch):
        store = InMemoryCheckpointStore()
        _setting(monkeypatch, "protected", explicit=True)
        await _first_pass(store, "r3")
        loaded = await store.load("r3")
        assert loaded is not None
        for key, step in loaded.steps.items():
            if PIN in key:
                step["result"] = {"mode": "something-else"}
        await store.save(loaded)

        resumed = _svc("GAMMA")
        await _resume(store, "r3", resumed)

        assert resumed.generate.await_count == 1
        assert UNTRUSTED_OPEN_PREFIX in _prompts(resumed)[0]


class TestARunFromBeforeTheMarkerExisted:
    async def test_it_resumes_on_raw_prompts_when_the_setting_was_never_set(
        self, monkeypatch
    ):
        store = InMemoryCheckpointStore()
        _setting(monkeypatch, "raw", explicit=False)
        await _first_pass(store, "old-1")
        await _forget_the_pin(store, "old-1")

        # The default has since moved to protected; nobody asked for it.
        _setting(monkeypatch, "protected", explicit=False)
        resumed = _svc("GAMMA")
        result = await _resume(store, "old-1", resumed)

        assert resumed.generate.await_count == 1
        assert [r.text for r in result.task_results] == ["ALPHA", "BETA", "GAMMA"]
        assert UNTRUSTED_OPEN_PREFIX not in _prompts(resumed)[0]
        stored = await store.load("old-1")
        assert stored is not None and _pins(stored) == []  # nothing recorded late

    async def test_an_operator_who_set_the_mode_decides_for_it(self, monkeypatch):
        store = InMemoryCheckpointStore()
        _setting(monkeypatch, "raw", explicit=False)
        await _first_pass(store, "old-2")
        await _forget_the_pin(store, "old-2")

        _setting(monkeypatch, "protected", explicit=True)
        resumed = _svc("GAMMA", "x")
        await _resume(store, "old-2", resumed)

        # The documented consequence of changing an explicit setting by hand:
        # the tasks after the first run again under the new prompts.
        assert resumed.generate.await_count == 2


class TestWhenTheRunIsNew:
    async def test_a_new_crew_in_a_run_with_other_steps_takes_the_current_setting(
        self, monkeypatch
    ):
        store = InMemoryCheckpointStore()
        checkpoint = Checkpoint(run_id="busy", query="q")
        await store.save(checkpoint)
        manager = CheckpointManager(store, checkpoint)
        await manager.run_step("lookup", {"q": 1}, AsyncMock(return_value="x"))
        _setting(monkeypatch, "protected", explicit=True)

        svc = _svc("ALPHA", "BETA", "GAMMA")
        await _crew(svc).run(checkpoint=manager)

        assert UNTRUSTED_OPEN_PREFIX in _prompts(svc)[1]
        assert _pins(checkpoint) == [{"mode": "protected"}]

    async def test_an_explicit_policy_is_never_recorded(self, monkeypatch):
        store = InMemoryCheckpointStore()
        _setting(monkeypatch, "protected", explicit=True)
        await _first_pass(store, "r5", handoff=RAW_HANDOFF)

        stored = await store.load("r5")
        assert stored is not None and _pins(stored) == []

    async def test_a_parallel_crew_records_nothing(self, monkeypatch):
        store = InMemoryCheckpointStore()
        checkpoint = Checkpoint(run_id="par", query="q")
        await store.save(checkpoint)
        _setting(monkeypatch, "protected", explicit=True)

        svc = _svc("a", "b")
        crew = Crew(
            agents=[Agent(llm_service=svc)],
            tasks=[Task("p1"), Task("p2")],
            process="parallel",
        )
        await crew.run(checkpoint=CheckpointManager(store, checkpoint))

        assert _pins(checkpoint) == []

    async def test_a_crew_without_a_checkpoint_resolves_the_setting(self, monkeypatch):
        _setting(monkeypatch, "protected", explicit=True)
        svc = _svc("ALPHA", "BETA", "GAMMA")

        await _crew(svc).run()

        assert UNTRUSTED_OPEN_PREFIX in _prompts(svc)[1]


class TestHierarchicalAndLegacy:
    async def test_a_legacy_hierarchical_run_replays_brief_task_and_review(
        self, monkeypatch
    ):
        store = InMemoryCheckpointStore()
        _setting(monkeypatch, "raw", explicit=False)
        approved = '{"reasoning": "ok", "verdict": "APPROVED"}'

        def build(worker: AsyncMock, manager: AsyncMock) -> Crew:
            return Crew(
                agents=[Agent(llm_service=worker)],
                tasks=[Task("t1"), Task("t2")],
                process="hierarchical",
                manager=Agent(llm_service=manager),
            )

        checkpoint = Checkpoint(run_id="h1", query="q")
        await store.save(checkpoint)
        worker, manager = _svc("one", _Crash("boom")), _svc("b1", approved, "b2")
        with pytest.raises(_Crash):
            await build(worker, manager).run(
                checkpoint=CheckpointManager(store, checkpoint)
            )
        await _forget_the_pin(store, "h1")

        _setting(monkeypatch, "protected", explicit=False)
        loaded = await store.load("h1")
        assert loaded is not None
        worker2, manager2 = _svc("two"), _svc(approved)
        result = await build(worker2, manager2).run(
            checkpoint=CheckpointManager(store, loaded)
        )

        # Task one (brief, work, review) replays; task two's brief replays; only
        # its work and its review run, on raw prompts.
        assert worker2.generate.await_count == 1
        assert manager2.generate.await_count == 1
        assert UNTRUSTED_OPEN_PREFIX not in _prompts(worker2)[0]
        assert [r.text for r in result.task_results] == ["one", "two"]


def test_a_mode_name_maps_to_its_policy():
    assert handoff_for_mode("raw") is RAW_HANDOFF
    assert handoff_for_mode("protected") is PROTECTED_HANDOFF
    assert handoff_for_mode("strict").on_directive == "quarantine"
    assert handoff_for_mode("anything-else") is PROTECTED_HANDOFF
