"""The request's approval controls, published like the loop budget."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.orchestration.budget_context import (
    RequestGate,
    activate_request_gate,
    deactivate_request_gate,
    get_request_gate,
)

pytestmark = [pytest.mark.unit]

SUPERVISED = AutonomyPolicy(level=AutonomyLevel.SUPERVISED)
FULL = AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS)


def test_nothing_is_bound_outside_a_request() -> None:
    assert get_request_gate() is None


def test_the_view_is_live_so_late_additions_are_seen() -> None:
    context: dict[str, Any] = {"autonomy_policy": SUPERVISED}
    token = activate_request_gate(context)
    try:
        gate = get_request_gate()
        assert gate is not None
        assert gate.checkpoint is None and gate.human_intervention is None
        context["checkpoint"] = "manager"
        context["human_intervention"] = "channel"
        assert gate.checkpoint == "manager"
        assert gate.human_intervention == "channel"
    finally:
        deactivate_request_gate(token)
    assert get_request_gate() is None


def test_the_view_cannot_write_back_to_the_request() -> None:
    context: dict[str, Any] = {"autonomy_policy": SUPERVISED}
    gate = RequestGate(context)

    assert not hasattr(gate, "__dict__")  # slots only: nothing to assign to
    with pytest.raises(AttributeError):
        gate.autonomy_policy = FULL  # type: ignore[misc]
    assert context["autonomy_policy"] is SUPERVISED


def test_the_contexts_policy_wins_over_the_fallback() -> None:
    assert RequestGate({}, autonomy_policy=FULL).autonomy_policy is FULL
    both = RequestGate({"autonomy_policy": SUPERVISED}, autonomy_policy=FULL)
    assert both.autonomy_policy is SUPERVISED
    assert RequestGate({}).autonomy_policy is None


def test_nested_activations_restore_the_outer_one() -> None:
    outer = activate_request_gate({"autonomy_policy": SUPERVISED})
    inner = activate_request_gate({"autonomy_policy": FULL})
    try:
        assert get_request_gate().autonomy_policy is FULL  # type: ignore[union-attr]
    finally:
        deactivate_request_gate(inner)
    try:
        assert get_request_gate().autonomy_policy is SUPERVISED  # type: ignore[union-attr]
    finally:
        deactivate_request_gate(outer)


@pytest.mark.asyncio
async def test_tasks_a_handler_starts_inherit_the_gate() -> None:
    token = activate_request_gate({"autonomy_policy": SUPERVISED})
    try:

        async def child() -> Any:
            gate = get_request_gate()
            return gate.autonomy_policy if gate is not None else None

        assert await asyncio.create_task(child()) is SUPERVISED
        assert await asyncio.to_thread(lambda: get_request_gate()) is not None
    finally:
        deactivate_request_gate(token)
