"""A durable run keeps the identity it started under.

A run that was started by a delegated agent is capped by the scopes the agent
was granted. A resume (the recovery sweep after a crash, the approval route, a
direct ``process(run_id=..., resume=True)``) re-enters the loop with the tenant
and nothing else, so the same run would finish with the owner's whole authority:
the cap lasted exactly until the first restart. The principal is therefore
recorded with the checkpoint's inputs when the run starts, and bound again, for
that run only, when it resumes.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from baselith.core.auth import (
    AgentPrincipal,
    bind_principal,
    current_principal,
    reset_principal,
)
from baselith.core.orchestration.checkpoint import (
    Checkpoint,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.recovery import resume_interrupted_runs

pytestmark = [pytest.mark.unit]

DELEGATION = AgentPrincipal(
    user_id="alice",
    tenant_id="default",  # the tenant the orchestration tests run under
    client_id="agent-7",
    scopes=frozenset({"reports:read"}),
    credential_id="jti-9",
)


def _orchestrator(store: Any, handler: Any) -> Any:
    from baselith.core.orchestration.orchestrator import Orchestrator

    orch = Orchestrator(checkpoint_store=store, default_intent="test_intent")
    orch.classify_intent_async = AsyncMock(return_value="test_intent")  # type: ignore[method-assign]
    orch._flow_handlers["test_intent"] = handler
    return orch


class _Peek:
    """A handler that records the principal the run sees."""

    def __init__(self) -> None:
        self.seen: list[AgentPrincipal | None] = []

    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        self.seen.append(current_principal())
        return {"response": "ok"}


async def _start_as(principal: AgentPrincipal | None, store: Any) -> _Peek:
    peek = _Peek()
    token = bind_principal(principal) if principal is not None else None
    try:
        await _orchestrator(store, peek).process("q", {}, run_id="run-p")
    finally:
        if token is not None:
            reset_principal(token)
    return peek


class TestRecordedWithTheRun:
    async def test_a_delegated_run_records_who_it_runs_as(self):
        store = InMemoryCheckpointStore()

        await _start_as(DELEGATION, store)

        stored = (await store.load("run-p")).inputs["_principal"]
        assert AgentPrincipal.from_dict(stored) == DELEGATION

    async def test_what_is_recorded_is_evidence_and_never_a_credential(self):
        store = InMemoryCheckpointStore()

        await _start_as(DELEGATION, store)

        stored = (await store.load("run-p")).inputs["_principal"]
        assert set(stored) == {
            "user_id",
            "tenant_id",
            "agent_id",
            "client_id",
            "scopes",
            "credential_id",
            "person",
        }

    async def test_a_run_nobody_authenticated_for_records_nothing(self):
        store = InMemoryCheckpointStore()

        await _start_as(None, store)

        assert "_principal" not in (await store.load("run-p")).inputs

    async def test_the_run_itself_sees_the_principal_it_was_started_under(self):
        peek = await _start_as(DELEGATION, InMemoryCheckpointStore())

        assert peek.seen == [DELEGATION]


class TestBoundAgainOnResume:
    async def _interrupted(self, principal: AgentPrincipal | None):
        store = InMemoryCheckpointStore()
        await _start_as(principal, store)
        store._store["run-p"]["status"] = "running"
        return store

    async def test_a_direct_resume_runs_under_the_stored_delegation(self):
        store = await self._interrupted(DELEGATION)
        peek = _Peek()

        await _orchestrator(store, peek).process("q", {}, run_id="run-p", resume=True)

        assert peek.seen == [DELEGATION]

    async def test_the_recovery_sweep_resumes_under_it_too(self):
        store = await self._interrupted(DELEGATION)
        peek = _Peek()

        report = await resume_interrupted_runs(_orchestrator(store, peek), store)

        assert report.resumed == ["run-p"]
        assert peek.seen == [DELEGATION]

    async def test_the_resume_leaves_nothing_bound_behind_it(self):
        store = await self._interrupted(DELEGATION)

        await _orchestrator(store, _Peek()).process(
            "q", {}, run_id="run-p", resume=True
        )

        assert current_principal() is None

    async def test_a_resume_that_is_cancelled_leaves_nothing_bound_either(self):
        store = await self._interrupted(DELEGATION)

        class _Cancelled:
            async def handle(self, query, context):
                raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await _orchestrator(store, _Cancelled()).process(
                "q", {}, run_id="run-p", resume=True
            )

        assert current_principal() is None

    async def test_the_caller_who_resumes_does_not_replace_the_run_identity(self):
        """An approver or an operator resumes; the run is still the agent's."""
        store = await self._interrupted(DELEGATION)
        peek = _Peek()
        operator = AgentPrincipal(user_id="root")
        token = bind_principal(operator)
        try:
            await _orchestrator(store, peek).process(
                "q", {}, run_id="run-p", resume=True
            )
            assert current_principal() is operator
        finally:
            reset_principal(token)

        assert peek.seen == [DELEGATION]

    async def test_a_run_with_no_stored_principal_keeps_what_the_caller_bound(self):
        store = await self._interrupted(None)
        peek = _Peek()
        caller = AgentPrincipal(user_id="alice")
        token = bind_principal(caller)
        try:
            await _orchestrator(store, peek).process(
                "q", {}, run_id="run-p", resume=True
            )
        finally:
            reset_principal(token)

        assert peek.seen == [caller]

    @pytest.mark.parametrize("garbage", [None, 5, "x", [], {"scopes": "all"}])
    async def test_an_unreadable_record_holds_nothing_it_never_widens(self, garbage):
        store = InMemoryCheckpointStore()
        await store.save(
            Checkpoint(run_id="run-g", query="q", inputs={"_principal": garbage})
        )
        peek = _Peek()

        await _orchestrator(store, peek).process("q", {}, run_id="run-g", resume=True)

        (seen,) = peek.seen
        assert seen is not None
        assert seen.delegated is True and seen.scopes == frozenset()

    async def test_a_record_of_another_tenant_holds_nothing(self):
        """The stored identity must be the checkpoint's tenant's, or it is not trusted."""
        store = InMemoryCheckpointStore()
        stored = AgentPrincipal(
            user_id="mallory", tenant_id="other", scopes=frozenset({"x"})
        )
        await store.save(
            Checkpoint(
                run_id="run-t",
                query="q",
                tenant_id="default",
                inputs={"_principal": stored.to_dict()},
            )
        )
        peek = _Peek()

        await _orchestrator(store, peek).process("q", {}, run_id="run-t", resume=True)

        (seen,) = peek.seen
        assert seen is not None
        assert seen.user_id != "mallory"
        assert seen.delegated is True and seen.scopes == frozenset()

    async def test_a_nested_process_does_not_release_the_outer_runs_identity(self):
        store = await self._interrupted(DELEGATION)
        seen_after: list[AgentPrincipal | None] = []

        class _Nesting:
            inner_done = False

            async def handle(self, query, context):
                if not _Nesting.inner_done:
                    _Nesting.inner_done = True
                    await orch.process("inner", context)
                    seen_after.append(current_principal())
                return {"response": "ok"}

        orch = _orchestrator(store, _Nesting())

        await orch.process("q", {}, run_id="run-p", resume=True)

        assert seen_after == [DELEGATION]
        assert current_principal() is None

    async def test_a_delegated_caller_resuming_cannot_widen_the_run(self):
        """A resume is not a way to take the authority of a run recorded uncapped."""
        store = await self._interrupted(
            AgentPrincipal(user_id="alice", tenant_id="default")
        )
        peek = _Peek()
        agent = AgentPrincipal(
            user_id="alice", client_id="agent-9", scopes=frozenset({"reports:read"})
        )
        token = bind_principal(agent)
        try:
            await _orchestrator(store, peek).process(
                "q", {}, run_id="run-p", resume=True
            )
        finally:
            reset_principal(token)

        (seen,) = peek.seen
        assert seen is not None
        assert seen.delegated is True and seen.scopes == frozenset({"reports:read"})

    async def test_two_delegations_meet_in_the_scopes_both_hold(self):
        store = await self._interrupted(
            AgentPrincipal(
                user_id="alice",
                tenant_id="default",
                client_id="agent-7",
                scopes=frozenset({"reports:read", "reports:write"}),
            )
        )
        peek = _Peek()
        token = bind_principal(
            AgentPrincipal(
                user_id="alice",
                client_id="agent-9",
                scopes=frozenset({"reports:read", "chat:write"}),
            )
        )
        try:
            await _orchestrator(store, peek).process(
                "q", {}, run_id="run-p", resume=True
            )
        finally:
            reset_principal(token)

        (seen,) = peek.seen
        assert seen is not None and seen.scopes == frozenset({"reports:read"})

    async def test_a_context_key_a_caller_chose_is_never_trusted(self):
        store = await self._interrupted(DELEGATION)
        peek = _Peek()

        await _orchestrator(store, peek).process(
            "q",
            {"_principal_undo": object(), "_principal": {"scopes": None}},
            run_id="run-p",
            resume=True,
        )

        assert peek.seen == [DELEGATION]
        assert current_principal() is None


class TestAWorkflowPausedAtAGate:
    """A workflow run is a durable run: the gate's approver is not the actor."""

    async def test_the_steps_after_the_gate_run_under_the_starting_delegation(self):
        from baselith.core.config.workflows import WorkflowsConfig
        from baselith.core.orchestration.checkpoint import (
            ApprovalPrincipal,
            record_approval_decision,
        )
        from baselith.core.workflows.builder import WorkflowBuilder
        from baselith.core.workflows.catalog import WorkflowCatalog
        from baselith.core.workflows.executor import WorkflowExecutor
        from baselith.core.workflows.runtime import COMPLETED, WorkflowRuntime

        seen: list[AgentPrincipal | None] = []

        def act(value: object) -> str:
            seen.append(current_principal())
            return "done"

        workflow = (
            WorkflowBuilder("gated")
            .start()
            .human("review")
            .tool("act", tool_id="act")
            .end()
            .build()
        )
        workflow.id = "gated"
        catalog = WorkflowCatalog()
        catalog.register(workflow)
        store = InMemoryCheckpointStore()
        runtime = WorkflowRuntime(
            catalog,
            config=WorkflowsConfig(WORKFLOWS_ENABLED="true"),
            executor_factory=lambda: WorkflowExecutor(tools={"act": act}),
            checkpoint_store=store,
        )

        token = bind_principal(DELEGATION)
        try:
            paused = await runtime.run("gated", "job")
        finally:
            reset_principal(token)
        await record_approval_decision(
            store,
            paused.run_id,
            True,
            approver=ApprovalPrincipal(id="carol", auth_method="test"),
        )
        resumed = await runtime.resume(paused.run_id)

        assert resumed.status == COMPLETED, resumed.error
        assert seen == [DELEGATION]
        assert current_principal() is None


class TestAStreamedRun:
    """``process_stream`` is the other door a resume comes through."""

    @staticmethod
    def _streaming(store: Any, seen: list[AgentPrincipal | None]) -> Any:
        from baselith.core.orchestration.orchestrator import Orchestrator

        class _Stream:
            async def handle(self, query: str, context: dict[str, Any]):
                seen.append(current_principal())
                yield "ok"

        orch = Orchestrator(checkpoint_store=store)
        orch._stream_handlers["s"] = _Stream()
        orch.classify_intent_async = AsyncMock(return_value="s")  # type: ignore[method-assign]
        return orch

    async def test_a_resumed_stream_runs_under_the_stored_delegation(self):
        store = InMemoryCheckpointStore()
        seen: list[AgentPrincipal | None] = []
        token = bind_principal(DELEGATION)
        try:
            first = self._streaming(store, seen)
            [c async for c in first.process_stream("q", {}, intent="s", run_id="run-s")]
        finally:
            reset_principal(token)
        store._store["run-s"]["status"] = "running"

        again = self._streaming(store, seen)
        [
            c
            async for c in again.process_stream(
                "q", {}, intent="s", run_id="run-s", resume=True
            )
        ]

        assert seen == [DELEGATION, DELEGATION]
        assert current_principal() is None
