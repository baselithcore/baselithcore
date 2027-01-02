"""The levels below the deployment: the tenant, the plugin, the job, the checkpoint.

Each can lower what the level above allows. None can raise it, and one that is
missing, broken or rewritten never leaves a run with more than it had.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from baselith.core.context import (
    plugin_scope,
    reset_tenant_context,
    set_tenant_context,
)
from baselith.core.orchestration.checkpoint import InMemoryCheckpointStore
from baselith.core.orchestration.limits import LoopLimits
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.orchestration.run_policy import (
    LOCKED,
    OPEN_LIMITS,
    RunPolicy,
    RunPolicyError,
)
from baselith.core.orchestration.run_policy_gate import hold_to_policy
from baselith.core.orchestration.run_policy_scope import (
    JOB_KEY,
    POLICY_KEY,
    RunPolicyScope,
    describe_run_policy,
    effective_run_policy,
    fails_closed,
    policy_from_meta,
    resume_run_policy,
    set_plugin_runtime_lookup,
    set_run_policy_resolver,
)
from baselith.core.plugins.permissions import PluginRuntime
from tests.unit.core.orchestration._run_policy_support import (
    FULL,
    SECURE,
    SEMI,
    SUPERVISED,
    clean_levels,
    deployment,
    run_under,
)

pytestmark = pytest.mark.unit

NO_WIPE = RunPolicy(name="no_wipe", denied_tools=frozenset({"wipe"}))


@pytest.fixture(autouse=True)
def _levels() -> Iterator[None]:
    with clean_levels():
        yield


@pytest.fixture
def acme() -> Iterator[None]:
    token = set_tenant_context("acme")
    yield
    reset_tenant_context(token)


def _raises(_name: str) -> RunPolicy:
    raise ConnectionError("no database")


@pytest.mark.usefixtures("acme")
class TestTenant:
    def test_it_narrows_the_deployment_for_that_tenant_only(self) -> None:
        set_run_policy_resolver({"acme": NO_WIPE}.get)
        assert effective_run_policy().denied_tools == {"wipe"}
        token = set_tenant_context("other")
        try:
            assert effective_run_policy() == RunPolicy(name="default")
        finally:
            reset_tenant_context(token)

    def test_what_it_asks_above_the_deployment_is_ignored_and_said_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        wide = RunPolicy(
            autonomy=FULL,
            limits=LoopLimits(max_iterations=900),
            denied_tools=frozenset({"wipe"}),
        )
        set_run_policy_resolver(lambda _tenant: wide)
        with deployment(SECURE):
            held = effective_run_policy()
            effective_run_policy()
        assert held.autonomy == SUPERVISED
        assert held.limits.max_iterations == 25
        assert held.denied_tools == {"wipe"}, "what it lowers still counts"
        assert caplog.text.count("run_policy_wider_value_ignored") == 1

    def test_and_refuses_the_run_when_strict(self) -> None:
        set_run_policy_resolver(lambda _tenant: RunPolicy(autonomy=FULL))
        with deployment(SECURE, run_policy_strict=True):
            with pytest.raises(RunPolicyError, match="tenant acme asks for more"):
                RunPolicyScope().__enter__()
            assert fails_closed("moderation")
            assert describe_run_policy()[0] == SECURE

    @pytest.mark.parametrize("broken", [_raises, lambda _tenant: {"autonomy": "full"}])
    def test_one_that_cannot_answer_locks_the_run(self, broken: Any) -> None:
        set_run_policy_resolver(broken)
        with RunPolicyScope():
            assert effective_run_policy().allowed_tools == frozenset()
            with pytest.raises(RunPolicyError):
                hold_to_policy({}, "read", "read_only")

    def test_it_is_read_once_for_a_run(self) -> None:
        asked: list[str] = []

        def resolver(tenant: str) -> None:
            asked.append(tenant)

        set_run_policy_resolver(resolver)
        with RunPolicyScope():
            for _ in range(5):
                effective_run_policy()
        assert asked == ["acme"]


class TestPlugin:
    def _lookup(self, **block: Any) -> Callable[[str], RunPolicy]:
        return lambda name: PluginRuntime(**block).policy(name)

    def test_its_block_holds_while_it_is_at_work(self) -> None:
        set_plugin_runtime_lookup(
            self._lookup(max_tool_calls=4, autonomy="supervised", denied_tools=["wipe"])
        )
        with RunPolicyScope():
            assert not effective_run_policy().restricts_tools
            with plugin_scope("notes"):
                held = effective_run_policy()
            assert not effective_run_policy().restricts_tools
        assert held.limits.max_tool_calls == 4
        assert held.limits.max_iterations == OPEN_LIMITS.max_iterations
        assert held.autonomy == SUPERVISED
        assert held.denied_tools == {"wipe"}

    def test_it_cannot_raise_anything(self) -> None:
        set_plugin_runtime_lookup(
            self._lookup(
                max_iterations=999,
                budget_usd=50.0,
                autonomy="fully_autonomous",
                allowed_tools=["wipe"],
            )
        )
        with deployment(SECURE), run_under(NO_WIPE), plugin_scope("notes"):
            held = effective_run_policy()
            assert held.limits.max_iterations == 25
            assert held.limits.budget_usd == 0.5
            assert held.autonomy == SUPERVISED
            with pytest.raises(RunPolicyError):
                hold_to_policy({}, "wipe", "read_only")

    def test_a_block_above_the_deployment_is_an_error_when_strict(self) -> None:
        set_plugin_runtime_lookup(self._lookup(autonomy="fully_autonomous"))
        with (
            deployment(SECURE, run_policy_strict=True),
            plugin_scope("notes"),
            pytest.raises(RunPolicyError, match="plugin notes"),
        ):
            hold_to_policy({}, "read", "read_only")

    def test_a_lookup_that_fails_refuses_where_declarations_are_enforced(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        set_plugin_runtime_lookup(_raises)
        with plugin_scope("notes"):
            assert effective_run_policy() == RunPolicy(name="default")
            assert "plugin_runtime_lookup_failed" in caplog.text
            with deployment(SECURE):
                assert effective_run_policy().allowed_tools == frozenset()

    @pytest.mark.parametrize(
        "bad", [{"max_iteration": 3}, {"autonomy": "full"}, {"budget_usd": -1}]
    )
    def test_a_mistyped_block_is_refused(self, bad: dict[str, Any]) -> None:
        with pytest.raises(ValueError):
            PluginRuntime(**bad)


class TestJob:
    """The record a job carries narrows the worker's own policy."""

    def test_a_record_reads_back(self) -> None:
        assert policy_from_meta({JOB_KEY: NO_WIPE.to_record()}) == NO_WIPE

    def test_a_missing_one_leaves_the_workers_own(self) -> None:
        assert policy_from_meta({}) is None
        with deployment(SECURE), RunPolicyScope(policy_from_meta({}), lock=True):
            assert effective_run_policy().autonomy == SUPERVISED

    @pytest.mark.parametrize("value", [None, "", {}, [], {"name": "open"}])
    def test_one_that_was_emptied_locks_the_job(self, value: Any) -> None:
        assert policy_from_meta({JOB_KEY: value}) == LOCKED

    def test_one_that_was_rewritten_locks_the_job(self) -> None:
        record = NO_WIPE.to_record()
        record["denied_tools"] = []
        assert policy_from_meta({JOB_KEY: record}) == LOCKED

    def test_a_loose_one_with_a_right_checksum_gains_nothing(self) -> None:
        """The checksum is no signature: the worker's own policy is the floor."""
        loose = RunPolicy(autonomy=FULL).to_record()
        with deployment(SECURE), RunPolicyScope(policy_from_meta({JOB_KEY: loose})):
            assert effective_run_policy().autonomy == SUPERVISED

    def test_a_worker_locks_the_job_a_strict_policy_would_refuse(self) -> None:
        set_run_policy_resolver(lambda _tenant: RunPolicy(autonomy=FULL))
        with deployment(SECURE, run_policy_strict=True):
            with RunPolicyScope(lock=True):
                assert effective_run_policy().allowed_tools == frozenset()


def _orchestrator(store: Any, handler: Any, **options: Any) -> Any:
    orch = Orchestrator(checkpoint_store=store, default_intent="test_intent", **options)
    orch.classify_intent_async = AsyncMock(return_value="test_intent")  # type: ignore[method-assign]
    orch._flow_handlers["test_intent"] = handler
    return orch


class _Peek:
    """A handler that keeps the policy and the caps its run sees."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.policies: list[RunPolicy] = []
        self.caps: list[LoopLimits] = []

    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        self.policies.append(effective_run_policy())
        self.caps.append(context["loop_budget"].limits)
        if self.fail:
            raise KeyboardInterrupt
        return {"response": "ok"}


class TestRun:
    async def test_the_orchestrator_binds_records_and_releases_it(self) -> None:
        store, peek = InMemoryCheckpointStore(), _Peek()
        set_run_policy_resolver(lambda _tenant: NO_WIPE)
        with deployment(SECURE):
            orch = _orchestrator(store, peek, autonomy_policy=FULL)
            await orch.process("q", {}, run_id="run-1")
            set_run_policy_resolver(None)
            assert effective_run_policy().denied_tools == frozenset(), "released"
        (held,) = peek.policies
        assert held.denied_tools == {"wipe"}
        assert held.name == SECURE
        recorded = (await store.load("run-1")).inputs[POLICY_KEY]  # type: ignore[union-attr]
        assert recorded["checksum"] == held.fingerprint
        assert RunPolicy.from_record(recorded) == held

    async def test_a_stream_runs_under_it_too(self) -> None:
        peek: list[RunPolicy] = []

        class Stream:
            async def handle(self, _query: str, _context: Any) -> Any:
                peek.append(effective_run_policy())
                yield "ok"

        orch = _orchestrator(None, _Peek())
        orch._stream_handlers["test_intent"] = Stream()
        with run_under(NO_WIPE):
            async for _chunk in orch.process_stream("q", {}):
                pass
        assert [p.denied_tools for p in peek] == [frozenset({"wipe"})]

    async def test_a_resumed_run_keeps_the_protections_it_started_under(self) -> None:
        store, peek = InMemoryCheckpointStore(), _Peek(fail=True)
        with deployment(SECURE), pytest.raises(KeyboardInterrupt):
            await _orchestrator(store, peek).process("q", {}, run_id="run-2")
        peek.fail = False
        with deployment("long-running"):
            await _orchestrator(store, peek).process(
                "q", {}, run_id="run-2", resume=True
            )
            assert effective_run_policy().autonomy is None, "for that run only"
        started, resumed = peek.policies
        assert resumed.autonomy == SUPERVISED
        assert resumed.declared_tools_only
        assert resumed.fail_closed == started.fail_closed
        # The caps are today's, so a run that spent them can be let go on.
        assert resumed.limits.max_iterations == 200

    def test_a_record_that_cannot_be_read_locks_the_resumed_run(self) -> None:
        with RunPolicyScope():
            resume_run_policy({POLICY_KEY: {"name": "default"}})
            assert effective_run_policy().allowed_tools == frozenset()

    def test_a_run_from_before_it_was_recorded_keeps_todays(self) -> None:
        with RunPolicyScope():
            resume_run_policy({"query": "q"})
            assert effective_run_policy() == RunPolicy(name="default")


class TestWorker:
    """What ``TenantAwareWorker.perform_job`` binds around the job."""

    def _run(self, monkeypatch: pytest.MonkeyPatch, meta: dict[str, Any]) -> RunPolicy:
        pytest.importorskip("rq")
        from baselith.core.task_queue.worker import TenantAwareWorker

        seen: list[RunPolicy] = []

        def inner(_self: Any, _job: Any, _queue: Any) -> bool:
            seen.append(effective_run_policy())
            return True

        monkeypatch.setattr("rq.worker.Worker.perform_job", inner)
        worker = TenantAwareWorker.__new__(TenantAwareWorker)
        TenantAwareWorker.perform_job(worker, MagicMock(meta=meta), MagicMock())
        return seen[0]

    def test_the_job_runs_under_the_policy_it_was_enqueued_under(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from baselith.core.task_queue.scheduler import _merge_meta

        with run_under(NO_WIPE.narrow(RunPolicy(autonomy=SEMI))):
            # A caller's own metadata does not replace it.
            meta = _merge_meta({JOB_KEY: RunPolicy().to_record(), "k": "v"})
        assert meta["k"] == "v"
        held = self._run(monkeypatch, meta)
        assert held.denied_tools == {"wipe"}
        assert held.autonomy == SEMI

    def test_a_tampered_job_runs_locked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        held = self._run(monkeypatch, {JOB_KEY: {"name": "x", "checksum": "0"}})
        assert held.allowed_tools == frozenset()
        assert effective_run_policy() == RunPolicy(name="default")
