"""``RunPolicy`` is a set of ceilings whose only operation lowers them.

The levels below the deployment (tenant, plugin, agent) are safe because of the
laws held here: what ``narrow`` returns never allows more than either side, in
whatever order and however often it is applied.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.orchestration.limits import LoopLimits
from baselith.core.orchestration.run_policy import (
    LOCKED,
    MODERATION,
    OPEN_LIMITS,
    TENANT_BUDGET,
    TOOL_LEDGER,
    RunPolicy,
)
from baselith.core.orchestration.run_policy_scope import deployment_policy
from tests.unit.core.orchestration._run_policy_support import SECURE, deployment

pytestmark = pytest.mark.unit

GOLDEN = Path(__file__).with_name("run_policy_golden")
TOOLS = ("read", "write", "wipe")

#: The first draw in a process scans every loaded module for constants: seconds on
#: a busy machine, once, whatever these strategies generate.
laws = settings(suppress_health_check=[HealthCheck.too_slow])

counts = st.integers(0, 1000) | st.just(OPEN_LIMITS.max_iterations)
amounts = st.floats(0, 100, allow_nan=False) | st.just(math.inf)
limits = st.builds(
    LoopLimits,
    max_iterations=counts,
    max_tool_calls=counts,
    budget_usd=amounts,
    max_tokens=st.none() | st.integers(0, 10**6),
    max_seconds=st.none() | st.floats(0, 10**5, allow_nan=False),
)
tools = st.frozensets(st.sampled_from(TOOLS))
policies = st.builds(
    RunPolicy,
    name=st.sampled_from(("a", "b")),
    limits=limits,
    autonomy=st.none()
    | st.builds(AutonomyPolicy, level=st.sampled_from(AutonomyLevel)),
    allowed_tools=st.none() | tools,
    denied_tools=tools,
    declared_tools_only=st.booleans(),
    plugin_permissions_enforced=st.booleans(),
    fail_closed=st.frozensets(
        st.sampled_from((TOOL_LEDGER, MODERATION, TENANT_BUDGET))
    ),
    strict=st.booleans(),
)


def _may_run(policy: RunPolicy, tool: str) -> bool:
    return tool not in policy.denied_tools and (
        policy.allowed_tools is None or tool in policy.allowed_tools
    )


def assert_no_wider(policy: RunPolicy, ceiling: RunPolicy) -> None:
    """``policy`` allows nothing ``ceiling`` does not, field by field."""
    for name, top in vars(ceiling.limits).items():
        value = getattr(policy.limits, name)
        assert top is None or (value is not None and value <= top), name
    if ceiling.autonomy is not None:
        assert policy.autonomy is not None
        for category in ("read_only", "mutating", "destructive", "self_modify"):
            if ceiling.autonomy.requires_approval(category):
                assert policy.autonomy.requires_approval(category), category
    for tool in TOOLS:
        assert _may_run(ceiling, tool) or not _may_run(policy, tool)
    assert policy.declared_tools_only >= ceiling.declared_tools_only
    assert policy.plugin_permissions_enforced >= ceiling.plugin_permissions_enforced
    assert policy.fail_closed >= ceiling.fail_closed
    assert policy.strict >= ceiling.strict


@laws
@given(policies, policies)
def test_the_result_is_no_wider_than_either_side(a: RunPolicy, b: RunPolicy) -> None:
    both = a.narrow(b)
    assert_no_wider(both, a)
    assert_no_wider(both, b)
    assert both.wider_fields(both) == ()


@laws
@given(policies, policies, policies)
def test_narrowing_is_monotone(a: RunPolicy, b: RunPolicy, c: RunPolicy) -> None:
    """A tighter level above never leaves a looser result below."""
    assert_no_wider(a.narrow(b).narrow(c), a.narrow(c))
    assert_no_wider(c.narrow(a.narrow(b)), c.narrow(a))


@laws
@given(policies, policies, policies)
def test_narrowing_is_associative(a: RunPolicy, b: RunPolicy, c: RunPolicy) -> None:
    assert a.narrow(b).narrow(c) == a.narrow(b.narrow(c))


@laws
@given(policies, policies)
def test_narrowing_is_idempotent_and_order_changes_nothing_allowed(
    a: RunPolicy, b: RunPolicy
) -> None:
    both = a.narrow(b)
    assert a.narrow(a) == a
    assert both.narrow(b) == both.narrow(a) == both
    assert both.fingerprint == b.narrow(a).fingerprint


@laws
@given(policies)
def test_a_policy_that_sets_nothing_changes_nothing(a: RunPolicy) -> None:
    assert a.narrow(RunPolicy()) == a
    assert a.wider_fields(RunPolicy()) == ()
    assert a.without_limits().limits == OPEN_LIMITS


@laws
@given(policies, policies)
def test_what_is_reported_as_wider_is_what_narrowing_takes_away(
    a: RunPolicy, b: RunPolicy
) -> None:
    both = a.narrow(b)
    for name in vars(OPEN_LIMITS):
        asked = getattr(b.limits, name)
        lowered = asked != getattr(OPEN_LIMITS, name) and asked != getattr(
            both.limits, name
        )
        assert (name in a.wider_fields(b)) is lowered


@laws
@given(policies)
def test_a_record_reads_back_as_the_same_policy(a: RunPolicy) -> None:
    record = json.loads(json.dumps(a.to_record()))
    assert RunPolicy.from_record(record) == a


@laws
@given(policies, st.data())
def test_a_record_changed_in_any_field_is_refused(
    a: RunPolicy, data: st.DataObject
) -> None:
    record = a.to_record()
    key = data.draw(st.sampled_from(sorted(set(record) - {"name"})))
    if data.draw(st.booleans()):
        del record[key]
    else:
        record[key] = data.draw(
            st.none() | st.integers() | st.text() | st.lists(st.text())
        )
    if record == a.to_record():
        return
    with pytest.raises(ValueError):
        RunPolicy.from_record(record)


@pytest.mark.parametrize("record", [None, [], "x", 7, {}, {"name": "a"}])
def test_something_else_than_a_record_is_refused(record: object) -> None:
    with pytest.raises(ValueError):
        RunPolicy.from_record(record)


def test_the_same_caps_written_as_other_numbers_are_the_same_policy() -> None:
    whole = RunPolicy(limits=LoopLimits(budget_usd=10, max_seconds=60))
    real = RunPolicy(limits=LoopLimits(budget_usd=10.0, max_seconds=60.0))
    assert whole.fingerprint == real.fingerprint
    assert json.dumps(whole.to_record()) == json.dumps(real.to_record())


def test_the_fingerprint_is_of_what_is_allowed_not_of_the_name() -> None:
    assert RunPolicy(name="a").fingerprint == RunPolicy(name="b").fingerprint
    assert RunPolicy().fingerprint != LOCKED.fingerprint
    denies_all = RunPolicy(allowed_tools=frozenset())
    assert denies_all.fingerprint != RunPolicy().fingerprint


@pytest.mark.parametrize("bad", [-1, math.nan])
def test_a_cap_that_is_not_one_is_refused(bad: float) -> None:
    with pytest.raises(ValueError, match="budget_usd"):
        RunPolicy(limits=LoopLimits(budget_usd=bad))


def test_a_control_nobody_defined_is_refused() -> None:
    with pytest.raises(ValueError, match="ledgr"):
        RunPolicy(fail_closed=frozenset({"ledgr"}))


@pytest.mark.parametrize("profile", ["default", SECURE, "long-running"])
def test_each_profile_is_what_its_golden_file_says(
    profile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change of a profile changes what a deployment allows: it shows here."""
    for name in ("LOOP_MAX_TOKENS", "LOOP_MAX_SECONDS", "LOOP_BUDGET_USD"):
        monkeypatch.delenv(f"ORCHESTRATOR_{name}", raising=False)
    with deployment(profile):
        policy = deployment_policy()
        written = {"policy": policy.to_dict(), "run_defaults": vars(LoopLimits())}
    golden = json.loads((GOLDEN / f"{profile}.json").read_text("utf-8"))
    assert written == golden


def test_it_is_not_part_of_the_public_facade() -> None:
    import baselith

    assert "RunPolicy" not in baselith.__all__
