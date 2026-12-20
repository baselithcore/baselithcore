"""``agent_tool`` under a checkpoint and under an approval policy."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from baselith.core.agent import Agent
from baselith.core.agent._nested import is_agent_tool
from baselith.core.agent.as_tool import agent_tool
from baselith.core.orchestration.autonomy import (
    DESTRUCTIVE,
    MUTATING,
    READ_ONLY,
    ApprovalPendingError,
    AutonomyLevel,
    AutonomyPolicy,
)
from baselith.core.orchestration.checkpoint import (
    STATUS_AWAITING_APPROVAL,
    Checkpoint,
    CheckpointManager,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_approvals import record_approval_decision
from baselith.core.orchestration.idempotency import InMemoryToolLedger
from tests.unit.core.agent._nested_support import (
    DIE,
    Died,
    Scripted,
    answer,
    call,
    last_observation,
    tool,
)
from tests.unit.core.agent.test_agent_request_gate import _Channel, _Request

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[4]
SUPERVISED = AutonomyPolicy(level=AutonomyLevel.SUPERVISED)
FULL = AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS)


async def _manager(store: InMemoryCheckpointStore, run_id: str) -> CheckpointManager:
    checkpoint = Checkpoint(run_id=run_id, query="q")
    await store.save(checkpoint)
    return CheckpointManager(store, checkpoint)


async def _reload(store: InMemoryCheckpointStore, run_id: str) -> CheckpointManager:
    loaded = await store.load(run_id)
    assert loaded is not None
    return CheckpointManager(store, loaded)


class _World:
    """One nested-agent scenario: a planner that hands work to a cleaner."""

    def __init__(
        self,
        parent_turns: list[Any],
        child_turns: list[Any],
        *,
        category: str | None = READ_ONLY,
        child_category: str = DESTRUCTIVE,
        tool_name: str = "wipe",
        **parent_kwargs: Any,
    ) -> None:
        self.effects: list[str] = []

        def act(target: str) -> str:
            self.effects.append(f"{tool_name}:{target}")
            return f"{tool_name}d {target}"

        self.child_service = Scripted(*child_turns)
        self.child = Agent(
            tools=[tool(tool_name, act, child_category)],
            llm_service=self.child_service,
            loop_limits=None,
            tool_ledger=InMemoryToolLedger(),
        )
        wrapper = agent_tool(
            self.child,
            name="cleaner",
            description="Cleans things up.",
            category=category,
            allow_lower_category=category == READ_ONLY,
        )
        self.parent_service = Scripted(*parent_turns)
        parent_kwargs.setdefault("loop_limits", None)
        self.planner = Agent(
            tools=[wrapper],
            llm_service=self.parent_service,
            tool_ledger=InMemoryToolLedger(),
            **parent_kwargs,
        )


@pytest.mark.asyncio
class TestANestedApprovalPausesTheOuterRun:
    async def test_the_pause_reaches_the_caller_and_the_checkpoint_keeps_it(
        self,
    ) -> None:
        store = InMemoryCheckpointStore()
        manager = await _manager(store, "req-1")
        world = _World(
            [call("cleaner", {"task": "wipe the db"}), answer("ok")],
            [call("wipe", {"target": "db"}), answer("done")],
        )

        with (
            _Request({"autonomy_policy": SUPERVISED, "checkpoint": manager}),
            pytest.raises(ApprovalPendingError) as paused,
        ):
            await world.planner.run("go", checkpoint=manager)

        assert paused.value.tool_name == "wipe"
        assert world.effects == []
        # The calling model was never told it "failed" and asked to try again.
        assert world.parent_service.calls == 1
        stored = await store.load("req-1")
        assert stored is not None and stored.status == STATUS_AWAITING_APPROVAL

    async def test_the_wrapper_is_gated_like_its_most_dangerous_tool(self) -> None:
        store = InMemoryCheckpointStore()
        manager = await _manager(store, "req-2")
        world = _World(
            [call("cleaner", {"task": "wipe the db"}), answer("ok")],
            [call("wipe", {"target": "db"}), answer("done")],
            category=None,
        )

        with (
            _Request({"autonomy_policy": SUPERVISED, "checkpoint": manager}),
            pytest.raises(ApprovalPendingError) as paused,
        ):
            await world.planner.run("go", checkpoint=manager)

        # Held at the wrapper: the nested agent never started.
        assert paused.value.tool_name == "cleaner"
        assert world.child_service.calls == 0

    async def test_approving_it_resumes_without_paying_for_the_nested_turns_again(
        self,
    ) -> None:
        store = InMemoryCheckpointStore()
        manager = await _manager(store, "req-3")
        first = _World(
            [call("cleaner", {"task": "wipe the db"}), answer("all clean")],
            [call("wipe", {"target": "db"}), answer("wiped it")],
        )
        with (
            _Request({"autonomy_policy": SUPERVISED, "checkpoint": manager}),
            pytest.raises(ApprovalPendingError),
        ):
            await first.planner.run("go", checkpoint=manager)
        assert await record_approval_decision(store, "req-3", True, approver="ops")

        resumed_manager = await _reload(store, "req-3")
        resumed = _World(
            [answer("all clean")],  # the first planner turn is replayed
            [answer("wiped it")],  # and so is the nested agent's first turn
        )
        resumed.effects = first.effects
        with _Request({"autonomy_policy": SUPERVISED, "checkpoint": resumed_manager}):
            result = await resumed.planner.run("go", checkpoint=resumed_manager)

        assert result.text == "all clean"
        assert first.effects == ["wipe:db"]
        assert resumed.parent_service.calls == 1
        assert resumed.child_service.calls == 1


@pytest.mark.asyncio
class TestResume:
    async def test_a_finished_nested_run_replays_as_one_recorded_observation(
        self,
    ) -> None:
        store = InMemoryCheckpointStore()
        first = _World(
            [call("cleaner", {"task": "pay"}), DIE],
            [call("pay", {"target": "ACME"}), answer("paid")],
            category=None,
            child_category=MUTATING,
            tool_name="pay",
        )
        with pytest.raises(Died):
            await first.planner.run("go", checkpoint=await _manager(store, "run-a"))

        resumed = _World(
            [answer("done")],
            [],
            category=None,
            child_category=MUTATING,
            tool_name="pay",
        )
        resumed.effects = first.effects
        result = await resumed.planner.run(
            "go", checkpoint=await _reload(store, "run-a")
        )

        assert result.text == "done"
        assert first.effects == ["pay:ACME"]
        assert resumed.child_service.calls == 0

    async def test_a_half_done_nested_run_replays_what_it_recorded(self) -> None:
        store = InMemoryCheckpointStore()
        first = _World(
            [call("cleaner", {"task": "pay"}), answer("never reached")],
            [call("pay", {"target": "ACME"}), DIE],
            category=None,
            child_category=MUTATING,
            tool_name="pay",
        )
        with pytest.raises(Died):
            await first.planner.run("go", checkpoint=await _manager(store, "run-b"))
        assert first.effects == ["pay:ACME"]

        resumed = _World(
            [answer("done")],  # the planner's first turn is replayed
            [answer("paid")],  # the nested agent's first turn is replayed
            category=None,
            child_category=MUTATING,
            tool_name="pay",
        )
        resumed.effects = first.effects
        result = await resumed.planner.run(
            "go", checkpoint=await _reload(store, "run-b")
        )

        assert result.text == "done"
        # The charge was not made again, and only the unrecorded turns ran.
        assert first.effects == ["pay:ACME"]
        assert resumed.child_service.calls == 1
        assert resumed.parent_service.calls == 1

    async def test_the_same_call_twice_keeps_its_own_records_across_a_resume(
        self,
    ) -> None:
        """A replayed first call must still draw its scope, or the second reuses it."""
        store = InMemoryCheckpointStore()
        first = _World(
            [
                call("cleaner", {"task": "same"}, call_id="c1"),
                call("cleaner", {"task": "same"}, call_id="c2"),
            ],
            [answer("first run"), DIE],
            category=None,
            child_category=READ_ONLY,
        )
        with pytest.raises(Died):
            await first.planner.run("go", checkpoint=await _manager(store, "run-c"))

        resumed = _World(
            [answer("finished")],  # both planner turns are replayed
            [answer("second run")],
            category=None,
            child_category=READ_ONLY,
        )
        result = await resumed.planner.run(
            "go", checkpoint=await _reload(store, "run-c")
        )

        assert result.text == "finished"
        # The second call really ran (its own scope), it did not read the first's.
        assert resumed.child_service.calls == 1
        assert "second run" in last_observation(resumed.parent_service)

    async def test_a_nested_agents_reveals_do_not_leak_into_the_outer_record(
        self,
    ) -> None:
        store = InMemoryCheckpointStore()
        manager = await _manager(store, "run-d")
        holder: dict[str, Agent[Any]] = {}

        def find_tools() -> str:
            return ",".join(holder["child"].reveal_tools(["stocks"]))

        child_service = Scripted(call("find_tools", {}), answer("found"))
        child = Agent(
            tools=[
                tool("find_tools", find_tools),
                tool("stocks", lambda: "10"),
            ],
            llm_service=child_service,
            loop_limits=None,
        )
        child.defer_tools(["stocks"])
        holder["child"] = child
        planner = Agent(
            tools=[agent_tool(child, name="finder", description="d")],
            llm_service=Scripted(call("finder", {"task": "t"}), answer("ok")),
            loop_limits=None,
        )

        await planner.run("go", checkpoint=manager)

        outer = [
            step
            for step in manager.checkpoint.steps.values()
            if step["tool_name"] == "finder"
        ]
        assert len(outer) == 1
        assert "revealed" not in outer[0]["result"]


@pytest.mark.asyncio
class TestAStandaloneParentsPolicy:
    @staticmethod
    def _scenario(**planner_kwargs: Any) -> tuple[_World, _Channel]:
        channel = _Channel(approve=True)
        world = _World(
            [call("cleaner", {"task": "wipe"}), answer("ok")],
            [call("wipe", {"target": "db"}), answer("done")],
            **planner_kwargs,
        )
        world.planner._human_intervention = channel
        return world, channel

    async def test_the_nested_agent_is_asked_about_under_the_parents_policy(
        self,
    ) -> None:
        world, channel = self._scenario(autonomy_policy=SUPERVISED)

        await world.planner.run("go")

        assert len(channel.asked) == 1
        assert world.effects == ["wipe:db"]

    async def test_without_a_policy_of_its_own_the_destructive_guard_stays(
        self,
    ) -> None:
        world, channel = self._scenario()

        await world.planner.run("go")

        assert channel.asked == []
        assert world.effects == []
        assert "declared destructive" in last_observation(world.child_service)

    async def test_an_agent_that_nests_by_hand_is_unchanged(self) -> None:
        """Only agents built with ``agent_tool`` publish their policy."""
        channel = _Channel(approve=True)
        world = _World([], [call("wipe", {"target": "db"}), answer("done")])

        async def delegate(task: str) -> str:
            """Hand a task to the cleaner."""
            return (await world.child.run(task)).text

        service = Scripted(call("delegate", {"task": "wipe"}), answer("ok"))
        planner = Agent(
            tools=[tool("delegate", delegate)],
            llm_service=service,
            autonomy_policy=SUPERVISED,
            loop_limits=None,
        )
        planner._human_intervention = channel

        await planner.run("go")

        assert channel.asked == []
        assert world.effects == []

    async def test_inside_a_request_the_requests_policy_stays_in_force(self) -> None:
        world, channel = self._scenario(autonomy_policy=SUPERVISED)

        with _Request({"autonomy_policy": FULL}):
            await world.planner.run("go")

        assert channel.asked == []
        assert world.effects == ["wipe:db"]


class TestStartupCost:
    def test_importing_the_agent_package_does_not_load_the_wrapper(self) -> None:
        probe = (
            "import sys\n"
            "from baselith.core.agent import Agent\n"
            "print('baselith.core.agent.as_tool' in sys.modules)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
            timeout=120,
            check=True,
        )

        assert result.stdout.strip() == "False"

    def test_a_plain_tool_is_not_an_agent_tool(self) -> None:
        assert is_agent_tool(tool("plain", lambda: "x")) is False


@pytest.mark.asyncio
class TestAmbientCheckpoint:
    async def test_a_parent_that_is_not_durable_still_records_the_nested_run(
        self,
    ) -> None:
        """Inside a durable request the nested agent joins the request's checkpoint."""
        from baselith.core.orchestration.checkpoint_scope import bind_checkpoint

        store = InMemoryCheckpointStore()
        manager = await _manager(store, "req-amb")
        world = _World(
            [call("cleaner", {"task": "tidy"}), answer("ok")],
            [answer("tidied")],
            category=None,
            child_category=READ_ONLY,
        )

        with bind_checkpoint(manager):
            await world.planner.run("go")

        recorded = [key for key in manager.checkpoint.steps if "agent_tool:" in key]
        assert recorded, "the nested agent's turn was not recorded under a child scope"
        # The parent had no checkpoint of its own, so its turns are not recorded.
        assert not [k for k in manager.checkpoint.steps if "agent_tool:" not in k]
