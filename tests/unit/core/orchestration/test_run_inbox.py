"""A message a user adds to a run is stored before it is promised, and read once per loop."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from baselith.core.api.events import EventType
from baselith.core.orchestration.checkpoint import (
    STATUS_COMPLETED,
    Checkpoint,
    CheckpointConflictError,
    CheckpointManager,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_scope import save_checkpoint
from baselith.core.orchestration.limits import LoopBudget, LoopLimits
from baselith.core.orchestration.run_events import (
    get_run_event_stream,
    reset_run_event_stream,
    set_run_event_broadcaster,
)
from baselith.core.orchestration.run_inbox import (
    MAX_MESSAGES,
    MESSAGES_KEY,
    RunFinishedError,
    RunInbox,
    RunInboxFullError,
    add_to_history,
    frame,
    is_framed,
    new_entry,
    stored_messages,
)
from baselith.core.reasoning.history import compact_message_history, compact_messages
from baselith.core.reasoning.history_summary import summarize_message_history
from baselith.core.services.llm.messages import (
    CONVERGENCE_NUDGE,
    Message,
    TextBlock,
    ToolResultBlock,
    render_for_completion,
)

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _clean():
    reset_run_event_stream()
    set_run_event_broadcaster(None)
    yield
    reset_run_event_stream()


async def _manager(store: Any = None) -> CheckpointManager:
    store = store or InMemoryCheckpointStore()
    run = Checkpoint(run_id="r", query="q")
    await store.save(run)
    return CheckpointManager(store, run)


def _texts(entries: list[dict[str, Any]]) -> list[str]:
    return [entry["text"] for entry in entries]


class _Slow(InMemoryCheckpointStore):
    """Saves that wait for ``gate`` and may then fail."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.gate.set()
        self.error: Exception | None = None

    async def save(self, checkpoint: Checkpoint) -> None:
        await self.gate.wait()
        if self.error is not None:
            raise self.error
        await super().save(checkpoint)


class TestStoring:
    async def test_the_message_is_in_the_store_when_the_call_returns(self) -> None:
        manager = await _manager()
        await manager.add_user_message(new_entry("m1", "use metres"))
        assert _texts(stored_messages(await manager.store.load("r"))) == ["use metres"]

    async def test_no_loop_sees_it_before_it_is_saved(self) -> None:
        store = _Slow()
        manager = await _manager(store)
        inbox = RunInbox(manager)
        store.gate.clear()
        adding = asyncio.create_task(manager.add_user_message(new_entry("m1", "x")))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert inbox.unread() == []
        store.gate.set()
        await adding
        assert _texts(inbox.unread()) == ["x"]

    async def test_a_failed_save_leaves_nothing_behind(self) -> None:
        store = _Slow()
        manager = await _manager(store)
        await manager.add_user_message(new_entry("m1", "kept"))
        store.error = ConnectionError("db")
        with pytest.raises(ConnectionError):
            await manager.add_user_message(new_entry("m2", "lost"))
        store.error = None
        await save_checkpoint(manager)
        assert _texts(RunInbox(manager).unread()) == ["kept"]
        assert _texts(stored_messages(await store.load("r"))) == ["kept"]

    async def test_it_does_not_race_the_steps_of_the_run(self) -> None:
        manager = await _manager()

        async def step(n: int) -> None:
            async def work() -> int:
                await asyncio.sleep(0)
                return n

            await manager.run_step("tool", {"n": n}, work)

        await asyncio.gather(
            *(step(n) for n in range(10)),
            *(manager.add_user_message(new_entry(f"m{n}", str(n))) for n in range(10)),
            *(save_checkpoint(manager.scope("unit", n)) for n in range(5)),
        )
        saved = await manager.store.load("r")
        assert len(saved.steps) == 10 and len(stored_messages(saved)) == 10

    async def test_the_same_id_is_stored_once(self) -> None:
        manager = await _manager()
        for _ in range(2):
            await manager.add_user_message(new_entry("m1", "x"))
        assert len(stored_messages(manager.checkpoint)) == 1

    async def test_a_finished_or_full_run_takes_no_more(self) -> None:
        manager = await _manager()
        for n in range(MAX_MESSAGES):
            await manager.add_user_message(new_entry(f"m{n}", "x"))
        with pytest.raises(RunInboxFullError):
            await manager.add_user_message(new_entry("over", "x"))
        manager.checkpoint.plugin_data[MESSAGES_KEY] = []
        manager.checkpoint.status = STATUS_COMPLETED
        with pytest.raises(RunFinishedError):
            await manager.add_user_message(new_entry("late", "x"))

    async def test_an_attempt_that_lost_the_run_cannot_store_one(self) -> None:
        manager = await _manager()
        other = await manager.store.load("r")
        await manager.store.save(other)
        with pytest.raises(CheckpointConflictError):
            await manager.add_user_message(new_entry("m1", "x"))
        assert RunInbox(manager).unread() == []


class TestReading:
    async def test_every_loop_reads_from_the_first_message(self) -> None:
        manager = await _manager()
        await manager.add_user_message(new_entry("m1", "one"))
        first, nested = RunInbox(manager), RunInbox(manager.scope("task", 1))
        assert first.take() == [frame("one")] and first.take() == []
        assert nested.take() == [frame("one")]
        await manager.add_user_message(new_entry("m2", "two"))
        assert first.take() == [frame("two")]

    async def test_the_event_names_the_message_once_and_never_its_text(self) -> None:
        manager = await _manager()
        await manager.add_user_message(new_entry("m1", "a secret plan"))
        async with get_run_event_stream().subscribe("r") as events:
            RunInbox(manager).take()
            RunInbox(manager).take()
            assert events._queue.qsize() == 1
            event = await anext(events)
        assert event.type is EventType.USER_MESSAGE
        assert event.data == {"run_id": "r", "message_id": "m1"}
        assert "secret" not in event.model_dump_json()

    async def test_a_resumed_run_does_not_announce_it_again(self) -> None:
        manager = await _manager()
        await manager.add_user_message(new_entry("m1", "x"))
        RunInbox(manager).take()
        await save_checkpoint(manager)
        resumed = CheckpointManager(manager.store, await manager.store.load("r"))
        async with get_run_event_stream().subscribe("r") as events:
            assert RunInbox(resumed).take() == [frame("x")]
            assert events._queue.empty()

    def test_outside_a_durable_run_there_is_nothing_to_read(self) -> None:
        inbox = RunInbox(None)
        history = [Message.user("q")]
        assert inbox.read_into(history) is history
        assert inbox.take() == []
        assert not inbox.wants_another_turn(5, None)

    async def test_an_answer_waits_only_while_there_is_room(self) -> None:
        manager = await _manager()
        inbox = RunInbox(manager)
        budget = LoopBudget(limits=LoopLimits(max_iterations=3))
        assert not inbox.wants_another_turn(1, budget)
        await manager.add_user_message(new_entry("m1", "x"))
        assert inbox.wants_another_turn(1, budget) and inbox.wants_another_turn(1, None)
        assert not inbox.wants_another_turn(0, budget)
        for _ in range(3):
            budget.tick()
        assert not inbox.wants_another_turn(1, budget)
        child = LoopBudget(limits=LoopLimits(max_iterations=9), parent=budget)
        assert not inbox.wants_another_turn(1, child)
        spent = LoopBudget(limits=LoopLimits(budget_usd=1.0), cost_usd=2.0)
        assert not inbox.wants_another_turn(1, spent)


class TestPlacement:
    def test_it_joins_the_tool_results_about_to_be_sent(self) -> None:
        results = Message.tool_results([ToolResultBlock(tool_use_id="t", content="r")])
        history = [Message.user("q"), Message.assistant("a"), results]
        sent = add_to_history(history, [frame("one"), frame("two")])
        assert [m.role for m in sent] == ["user", "assistant", "user"]
        assert isinstance(sent[-1].content[0], ToolResultBlock)
        assert "one" in sent[-1].text and "two" in sent[-1].text
        assert len(results.content) == 1, "the caller's message was changed"

    def test_after_an_answer_it_is_a_turn_of_its_own(self) -> None:
        sent = add_to_history([Message.user("q"), Message.assistant("a")], ["x"])
        assert [m.role for m in sent] == ["user", "assistant", "user"]

    def test_it_does_not_run_into_the_question(self) -> None:
        sent = add_to_history([Message.user("q")], [frame("x")])
        assert sent[0].text.startswith("q\n\n") and len(sent) == 1

    def test_a_message_cannot_break_the_frame(self) -> None:
        assert "{text}" in frame("{text}") and is_framed(frame("{0}"))


class TestCompaction:
    LONG = "keep every word of this " * 40

    def _history(self) -> list[Message]:
        turns = [Message.user("task")]
        for n in range(8):
            turns.append(Message.assistant(f"step {n} " + "y" * 900))
            turns.append(
                Message.tool_results(
                    [ToolResultBlock(tool_use_id=str(n), content="z" * 900)]
                )
            )
        turns[2] = add_to_history(turns[:3], [frame(self.LONG)])[-1]
        return turns

    def test_shortening_old_turns_keeps_what_the_user_said(self) -> None:
        compacted = compact_message_history(self._history(), max_tokens=500)
        assert compacted[2].content[0].content.startswith("[compacted]")
        assert self.LONG in compacted[2].text

    def test_so_does_the_text_loop(self) -> None:
        messages = [
            {"role": "user", "content": "task"},
            {"role": "user", "content": frame(self.LONG)},
            *({"role": "user", "content": "Observation: " + "z" * 900},) * 8,
        ]
        compacted = compact_messages(messages, max_tokens=300)
        assert compacted[1]["content"] == frame(self.LONG)
        assert compacted[2]["content"].startswith("[compacted]")

    async def test_a_summary_moves_it_to_the_task_verbatim(self) -> None:
        class _Summariser:
            async def generate_response(self, prompt: str, **_: Any) -> str:
                return "notes"

        kept = await summarize_message_history(
            self._history(), _Summariser(), max_tokens=500, keep_recent=2
        )
        assert kept is not None and len(kept) < 8
        assert kept[0].text.startswith("task") and self.LONG in kept[0].text
        assert isinstance(kept[0].content[-1], TextBlock)
        assert self.LONG not in kept[1].text


def test_a_flattened_conversation_is_not_told_to_stop_looking() -> None:
    """The convergence nudge contradicts a user who just changed the question."""
    results = Message.tool_results([ToolResultBlock(tool_use_id="t", content="r")])
    history = [Message.user("q"), Message.assistant("a"), results]
    spoken = add_to_history(history, [frame("I meant the other one")])
    assert CONVERGENCE_NUDGE in render_for_completion(history)
    assert CONVERGENCE_NUDGE not in render_for_completion(spoken)
    again = [*spoken, Message.assistant("b"), results]
    assert CONVERGENCE_NUDGE in render_for_completion(again)
    assert CONVERGENCE_NUDGE not in render_for_completion([Message.user("q")])


async def test_a_message_waits_for_the_step_being_saved() -> None:
    class _Slow(InMemoryCheckpointStore):
        saving = most = 0

        async def save(self, checkpoint: Checkpoint) -> None:
            self.saving += 1
            self.most = max(self.most, self.saving)
            await asyncio.sleep(0.01)
            await super().save(checkpoint)
            self.saving -= 1

    store, run = _Slow(), Checkpoint(run_id="r")
    await store.save(run)
    manager = CheckpointManager(store, run)
    await asyncio.gather(
        manager._persist(), manager.add_user_message(new_entry("m", "x"))
    )
    assert store.most == 1
    saved = await store.load("r")
    assert [entry["id"] for entry in stored_messages(saved)] == ["m"]
