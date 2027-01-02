"""A job's principal is a cap: it must survive a replay and cannot be overridden.

The principal a job was enqueued under travels in its metadata. Three ways to lose
it silently were found in review: a caller-supplied ``meta`` replacing the ambient
principal, a dead-lettered job replayed without it, and a record the worker could
not read being treated as "not a delegation".
"""

from __future__ import annotations

import types
from unittest.mock import patch

import pytest

from baselith.core.auth import (
    AgentPrincipal,
    bind_principal,
    current_principal,
    reset_principal,
)
from baselith.core.task_queue.dead_letter import DeadLetterQueue
from baselith.core.task_queue.scheduler import _merge_meta, ambient_job_meta
from baselith.core.task_queue.worker import _bind_job_principal

from .test_dead_letter import FakeRedis

pytestmark = [pytest.mark.unit]

DELEGATION = AgentPrincipal(
    user_id="alice", client_id="agent-7", scopes=frozenset({"reports:read"})
)


class TestTheMetaMerge:
    def test_a_caller_cannot_replace_the_ambient_principal(self):
        token = bind_principal(DELEGATION)
        try:
            merged = _merge_meta({"principal": {"user_id": "mallory", "scopes": None}})
        finally:
            reset_principal(token)

        assert AgentPrincipal.from_dict(merged["principal"]) == DELEGATION

    def test_a_caller_cannot_plant_one_where_none_is_bound(self):
        merged = _merge_meta({"principal": DELEGATION.to_dict()})

        assert "principal" not in merged

    def test_the_rest_of_the_callers_meta_still_wins(self):
        merged = _merge_meta({"tenant_id": "acme"})

        assert merged["tenant_id"] == "acme"


class TestTheEnqueueSide:
    def test_a_principal_that_cannot_be_read_is_enqueued_as_holding_nothing(self):
        class _Broken:
            def to_dict(self):
                raise RuntimeError("cannot serialise")

        with patch("baselith.core.auth.current_principal", return_value=_Broken()):
            meta = ambient_job_meta()

        assert AgentPrincipal.from_dict(meta["principal"]).scopes == frozenset()


class TestTheWorkerRead:
    def test_no_record_binds_nothing(self):
        assert _bind_job_principal({}) is None

    @pytest.mark.parametrize("garbage", [None, 5, "x", [], {"scopes": "all"}])
    def test_a_record_it_cannot_read_binds_a_principal_that_holds_nothing(
        self, garbage
    ):
        token = _bind_job_principal({"principal": garbage})
        try:
            bound = current_principal()
        finally:
            reset_principal(token)

        assert bound is not None
        assert bound.delegated is True and bound.scopes == frozenset()


def _job(meta):
    return types.SimpleNamespace(
        id="job-1",
        func_name="baselith.core.task_queue.jobs.reindex",
        origin="default",
        data=b"",
        meta=meta,
        args=(),
        kwargs={},
        retries_left=0,
    )


class TestTheDeadLetterReplay:
    @staticmethod
    def _replay(dlq: DeadLetterQueue, record_id: str) -> dict:
        captured: dict = {}

        class _Queue:
            def enqueue(self, func, *args, **kwargs):
                captured.update(kwargs)
                return types.SimpleNamespace(id="new-job")

        with patch(
            "baselith.core.task_queue.dead_letter.get_queue", return_value=_Queue()
        ):
            dlq.replay(record_id)
        return captured

    def test_a_replayed_job_runs_under_the_principal_it_was_enqueued_under(self):
        dlq = DeadLetterQueue(connection=FakeRedis())
        dlq.record(
            _job({"tenant_id": "acme", "principal": DELEGATION.to_dict()}),
            "boom",
            "tb",
        )

        meta = self._replay(dlq, "job-1")["meta"]

        assert AgentPrincipal.from_dict(meta["principal"]) == DELEGATION
        assert meta["tenant_id"] == "acme" and meta["replayed_from"] == "job-1"

    @pytest.mark.parametrize("unencodable", [None, "circular"])
    def test_a_principal_that_cannot_be_stored_replays_as_one_that_holds_nothing(
        self, unencodable
    ):
        meta: dict = {"tenant_id": "acme"}
        if unencodable == "circular":
            loop: dict = {}
            loop["self"] = loop
            meta["principal"] = loop
        else:
            meta["principal"] = None
        dlq = DeadLetterQueue(connection=FakeRedis())
        dlq.record(_job(meta), "boom", "tb")

        replayed = self._replay(dlq, "job-1")["meta"]

        assert "principal" in replayed
        assert AgentPrincipal.from_dict(replayed["principal"]).scopes == frozenset()

    def test_a_job_that_had_none_replays_without_one(self):
        dlq = DeadLetterQueue(connection=FakeRedis())
        dlq.record(_job({"tenant_id": "acme"}), "boom", "tb")

        meta = self._replay(dlq, "job-1")["meta"]

        assert "principal" not in meta

    def test_a_record_stored_before_this_replays_as_it_did(self):
        redis = FakeRedis()
        dlq = DeadLetterQueue(connection=redis)
        dlq.record(_job({"tenant_id": "acme"}), "boom", "tb")
        for fields in redis.hashes.values():
            fields.pop("principal", None)  # as an older version wrote it

        meta = self._replay(dlq, "job-1")["meta"]

        assert "principal" not in meta

    @pytest.mark.parametrize("storable", [True, False])
    def test_a_replay_keeps_the_run_policy_and_locks_when_it_cannot(self, storable):
        from baselith.core.orchestration.run_policy import LOCKED, RunPolicy
        from baselith.core.orchestration.run_policy_scope import policy_from_meta

        names = {"wipe"} if storable else {f"tool-{i}" for i in range(2000)}
        policy = RunPolicy(denied_tools=frozenset(names))
        dlq = DeadLetterQueue(connection=FakeRedis())
        dlq.record(_job({"run_policy": policy.to_record()}), "boom", "tb")

        meta = self._replay(dlq, "job-1")["meta"]

        assert policy_from_meta(meta) == (policy if storable else LOCKED)
