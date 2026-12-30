"""Only a person has memories."""

from __future__ import annotations

import dataclasses

from baselith.core.auth.principal import AgentPrincipal, acting_as
from baselith.core.context import reset_user_context, set_user_context
from baselith.core.services.user_memory.owner import current_owner

ANN = AgentPrincipal(user_id="ann", tenant_id="acme", person=True)


def test_a_person_owns_and_nobody_else_does() -> None:
    with acting_as(ANN):
        assert current_owner() == "ann"
        with acting_as(dataclasses.replace(ANN, person=False)):
            assert current_owner() is None
        # An agent resuming the person's run narrows its scopes.
        with acting_as(dataclasses.replace(ANN, scopes=frozenset({"chat:write"}))):
            assert current_owner() is None


def test_a_user_id_nobody_authenticated_owns_nothing() -> None:
    assert current_owner() is None
    token = set_user_context("ann")
    try:
        assert current_owner() is None
    finally:
        reset_user_context(token)


def test_a_queued_job_keeps_the_answer_and_an_old_one_has_none() -> None:
    record = ANN.to_dict()
    with acting_as(AgentPrincipal.from_dict(record)):
        assert current_owner() == "ann"
    del record["person"]
    with acting_as(AgentPrincipal.from_dict(record)):
        assert current_owner() is None
