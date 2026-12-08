"""The principal: who acts, through which client, for which user.

A delegated agent is the user plus an ``act`` naming the client, with scopes
narrowed by the exchange. The request knows it; the places where work happens
without the request (a queued job, a resumed run, an agent's tool call) did
not. The principal is the narrow, serialisable projection of that identity that
travels there.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest

from baselith.core.auth import (
    AgentPrincipal,
    AuthRole,
    AuthUser,
    bind_principal,
    current_principal,
    principal_from_user,
    reset_principal,
)
from baselith.core.auth.principal import acting_as, bound_stream

pytestmark = [pytest.mark.unit]


def _delegated(scopes=("reports:read",), client="agent-7") -> AuthUser:
    return AuthUser(
        user_id="alice",
        tenant_id="acme",
        roles={AuthRole.ADMIN},
        scopes=set(scopes),
        token_id="jti-1",
        metadata={"act": {"sub": client, "client_id": client}},
    )


class TestFromAnIdentity:
    def test_a_delegation_names_the_client_and_keeps_its_scopes(self):
        principal = principal_from_user(_delegated())

        assert principal.user_id == "alice" and principal.tenant_id == "acme"
        assert principal.client_id == "agent-7"
        assert principal.scopes == frozenset({"reports:read"})
        assert principal.delegated is True
        assert principal.credential_id == "jti-1"

    def test_a_delegation_with_no_scope_is_delegated_and_holds_nothing(self):
        principal = principal_from_user(_delegated(scopes=()))

        assert principal.delegated is True
        assert principal.scopes == frozenset()

    def test_a_session_is_not_a_delegation(self):
        principal = principal_from_user(AuthUser(user_id="alice", tenant_id="acme"))

        assert principal.delegated is False
        assert principal.scopes is None and principal.client_id is None

    def test_an_impersonation_is_not_a_delegation(self):
        user = AuthUser(
            user_id="alice", metadata={"act": {"sub": "root-admin"}}, scopes={"x"}
        )

        principal = principal_from_user(user)

        assert principal.delegated is False and principal.client_id is None

    def test_an_api_key_is_not_a_delegation(self):
        user = AuthUser(
            user_id="alice",
            metadata={"auth_method": "api_key", "scopes": ["users.read"]},
        )

        assert principal_from_user(user).delegated is False

    def test_the_anonymous_caller_is_nobody(self):
        user = AuthUser(user_id="anonymous", roles={AuthRole.ANONYMOUS})

        assert principal_from_user(user).user_id is None

    def test_the_agent_is_named_by_the_caller_and_never_by_the_token(self):
        principal = principal_from_user(_delegated(), agent_id="researcher")

        assert principal.agent_id == "researcher"
        assert principal_from_user(_delegated()).agent_id is None

    def test_a_double_that_only_looks_delegated_is_not_one(self):
        class Truthy:
            user_id, tenant_id, token_id = "u", "t", None
            is_authenticated = True
            is_agent_delegated = "yes"
            metadata = {"act": {"client_id": "x"}}

        assert principal_from_user(Truthy()).delegated is False  # type: ignore[arg-type]


class TestTheValue:
    def test_it_cannot_be_edited(self):
        principal = AgentPrincipal(user_id="alice")

        with pytest.raises(dataclasses.FrozenInstanceError):
            principal.user_id = "mallory"  # type: ignore[misc]

    def test_naming_the_agent_returns_a_copy(self):
        base = AgentPrincipal(user_id="alice", scopes=frozenset({"a"}))

        named = base.with_agent("researcher")

        assert named.agent_id == "researcher" and base.agent_id is None
        assert named.scopes == base.scopes

    def test_it_round_trips_through_json(self):
        original = principal_from_user(_delegated(("b", "a")), agent_id="researcher")

        restored = AgentPrincipal.from_dict(json.loads(json.dumps(original.to_dict())))

        assert restored == original

    def test_a_delegation_and_a_session_stay_different_after_a_round_trip(self):
        none = AgentPrincipal(user_id="alice", scopes=None)
        empty = AgentPrincipal(user_id="alice", scopes=frozenset())

        assert AgentPrincipal.from_dict(none.to_dict()).delegated is False
        assert AgentPrincipal.from_dict(empty.to_dict()).delegated is True

    def test_the_serialised_scopes_are_sorted_so_the_record_is_stable(self):
        principal = AgentPrincipal(scopes=frozenset({"b", "a"}))

        assert principal.to_dict()["scopes"] == ["a", "b"]

    @pytest.mark.parametrize("garbage", [None, 5, "x", [], ["scopes"]])
    def test_a_record_that_cannot_be_read_holds_nothing(self, garbage):
        """Unreadable is not 'not narrowed': a stored cap must not fail open."""
        principal = AgentPrincipal.from_dict(garbage)  # type: ignore[arg-type]

        assert principal.delegated is True
        assert principal.scopes == frozenset()

    @pytest.mark.parametrize("junk", ["all", 5, {"a": 1}, True])
    def test_scopes_that_cannot_be_read_hold_nothing(self, junk):
        principal = AgentPrincipal.from_dict({"user_id": "alice", "scopes": junk})

        assert principal.delegated is True and principal.scopes == frozenset()
        assert principal.user_id == "alice"

    def test_a_record_with_no_scopes_is_not_a_delegation(self):
        for record in ({"user_id": "alice"}, {"user_id": "alice", "scopes": None}):
            assert AgentPrincipal.from_dict(record).delegated is False

    def test_a_field_of_the_wrong_type_is_dropped_not_guessed(self):
        principal = AgentPrincipal.from_dict(
            {"user_id": 5, "agent_id": [], "scopes": None}
        )

        assert principal.user_id is None and principal.agent_id is None

    def test_stored_values_are_bounded(self):
        data = {"user_id": "u" * 10_000, "scopes": [f"s{i}" for i in range(10_000)]}

        principal = AgentPrincipal.from_dict(data)

        assert len(principal.user_id or "") <= 256
        assert len(principal.scopes or ()) <= 256


class TestTheAmbientPrincipal:
    def test_nothing_is_bound_by_default(self):
        assert current_principal() is None

    def test_binding_and_resetting(self):
        principal = AgentPrincipal(user_id="alice")

        token = bind_principal(principal)
        try:
            assert current_principal() is principal
        finally:
            reset_principal(token)

        assert current_principal() is None

    async def test_a_task_started_inside_inherits_and_a_sibling_does_not(self):
        principal = AgentPrincipal(user_id="alice")

        async def read() -> AgentPrincipal | None:
            return current_principal()

        token = bind_principal(principal)
        try:
            inside = await asyncio.create_task(read())
        finally:
            reset_principal(token)
        outside = await asyncio.create_task(read())

        assert inside is principal and outside is None


class TestActingAs:
    def test_it_binds_for_the_body_and_restores_after(self):
        principal = AgentPrincipal(user_id="alice")

        with acting_as(principal):
            assert current_principal() is principal

        assert current_principal() is None

    def test_it_restores_after_a_failure(self):
        with pytest.raises(RuntimeError), acting_as(AgentPrincipal(user_id="alice")):
            raise RuntimeError("boom")

        assert current_principal() is None

    def test_nobody_is_a_no_op_and_keeps_what_was_bound(self):
        outer = AgentPrincipal(user_id="alice")
        token = bind_principal(outer)
        try:
            with acting_as(None):
                assert current_principal() is outer
        finally:
            reset_principal(token)


class TestBoundStream:
    @staticmethod
    async def _source(seen: list, closed: list):
        try:
            for item in ("a", "b", "c"):
                seen.append(current_principal())
                yield item
        finally:
            closed.append(True)

    async def test_each_step_runs_under_it_and_the_consumer_never_does(self):
        principal = AgentPrincipal(user_id="alice", scopes=frozenset({"x"}))
        seen: list = []
        between: list = []

        async for _ in bound_stream(principal, self._source(seen, [])):
            between.append(current_principal())

        assert seen == [principal] * 3
        assert between == [None] * 3

    async def test_with_nobody_it_passes_the_stream_through(self):
        seen: list = []

        items = [i async for i in bound_stream(None, self._source(seen, []))]

        assert items == ["a", "b", "c"] and seen == [None] * 3

    async def test_with_nobody_it_is_the_very_stream_so_closing_it_closes_the_source(
        self,
    ):
        """A wrapper that merely iterates would leave the source to the GC."""
        closed: list = []
        source = self._source([], closed)

        stream = bound_stream(None, source)
        assert stream is source

        assert await stream.__anext__() == "a"
        await stream.aclose()
        assert closed == [True]

    async def test_closing_it_early_closes_the_source(self):
        closed: list = []
        stream = bound_stream(AgentPrincipal(user_id="alice"), self._source([], closed))

        assert await stream.__anext__() == "a"
        await stream.aclose()

        assert closed == [True]
        assert current_principal() is None
