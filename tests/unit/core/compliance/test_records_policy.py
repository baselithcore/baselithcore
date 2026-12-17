"""The records-policy seam: which rules an institution assigned to a plugin.

The four answers must stay distinct, because a consumer acts differently on each:
no resolver (the regime cannot apply here), nothing assigned, a policy, and a
resolver that did not answer.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from baselith.core.compliance import (
    EgressDestination,
    PolicyStatus,
    RecordsPolicy,
    invalidate_records_policy,
    register_policy_consumer,
    register_records_policy_resolver,
    registered_policy_consumers,
    resolve_records_policy,
    unregister_records_policy_resolver,
)
from baselith.core.compliance import records_policy as rp

pytestmark = [pytest.mark.unit]

NOW = datetime(2026, 12, 15, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _clean():
    rp.reset_records_policy()
    yield
    rp.reset_records_policy()


def _policy(tenant: str = "uni-a", plugin: str = "tutor", **kw) -> RecordsPolicy:
    return RecordsPolicy(regime="ferpa", tenant_id=tenant, plugin=plugin, **kw)


async def test_no_resolver_means_the_regime_cannot_apply():
    result = await resolve_records_policy("ferpa", "tutor", "uni-a")
    assert result.status is PolicyStatus.ABSENT
    assert not result.enforced


async def test_nothing_assigned_is_not_enforced():
    async def resolver(plugin, tenant):
        return None

    register_records_policy_resolver("ferpa", resolver)
    result = await resolve_records_policy("ferpa", "tutor", "uni-a")
    assert result.status is PolicyStatus.UNASSIGNED
    assert not result.enforced


async def test_an_assigned_policy_is_enforced_and_scoped_by_what_it_is_asked():
    async def resolver(plugin, tenant):
        return (
            _policy(tenant, plugin) if (plugin, tenant) == ("tutor", "uni-a") else None
        )

    register_records_policy_resolver("ferpa", resolver)
    a = await resolve_records_policy("ferpa", "tutor", "uni-a")
    b = await resolve_records_policy("ferpa", "tutor", "uni-b")
    assert a.status is PolicyStatus.ASSIGNED and a.enforced and not a.stale
    assert (
        b.status is PolicyStatus.UNASSIGNED
    )  # one institution's policy never reaches another


async def test_a_resolver_that_never_answered_is_unavailable_and_enforced():
    async def resolver(plugin, tenant):
        raise RuntimeError("down")

    register_records_policy_resolver("ferpa", resolver)
    result = await resolve_records_policy("ferpa", "tutor", "uni-a")
    assert result.status is PolicyStatus.UNAVAILABLE
    assert result.enforced  # a consumer must refuse, not assume nothing applies


async def test_the_last_known_policy_carries_on_when_the_resolver_goes_down(
    monkeypatch,
):
    state = {"down": False}

    async def resolver(plugin, tenant):
        if state["down"]:
            raise RuntimeError("down")
        return _policy(tenant, plugin, version=3)

    register_records_policy_resolver("ferpa", resolver)
    first = await resolve_records_policy("ferpa", "tutor", "uni-a")
    assert first.policy is not None and first.policy.version == 3

    state["down"] = True
    monkeypatch.setattr(rp, "CACHE_TTL_SECONDS", 0.0)  # force a fresh ask
    again = await resolve_records_policy("ferpa", "tutor", "uni-a")
    assert again.status is PolicyStatus.ASSIGNED
    assert again.stale
    assert again.policy is not None and again.policy.version == 3


async def test_an_unassigned_answer_clears_what_was_remembered(monkeypatch):
    answers = [_policy(), None]

    async def resolver(plugin, tenant):
        return answers.pop(0)

    register_records_policy_resolver("ferpa", resolver)
    monkeypatch.setattr(rp, "CACHE_TTL_SECONDS", 0.0)
    assert (await resolve_records_policy("ferpa", "tutor", "uni-a")).enforced
    assert (
        await resolve_records_policy("ferpa", "tutor", "uni-a")
    ).status is PolicyStatus.UNASSIGNED

    async def broken(plugin, tenant):
        raise RuntimeError("down")

    register_records_policy_resolver("ferpa", broken)
    # the assignment was removed, so a later outage must not resurrect it
    assert (
        await resolve_records_policy("ferpa", "tutor", "uni-a")
    ).status is PolicyStatus.UNAVAILABLE


async def test_answers_are_reused_and_invalidation_forces_a_fresh_ask():
    calls: list[int] = []

    async def resolver(plugin, tenant):
        calls.append(1)
        return _policy(tenant, plugin, version=len(calls))

    register_records_policy_resolver("ferpa", resolver)
    await resolve_records_policy("ferpa", "tutor", "uni-a")
    await resolve_records_policy("ferpa", "tutor", "uni-a")
    assert len(calls) == 1
    invalidate_records_policy("ferpa", "tutor", "uni-a")
    fresh = await resolve_records_policy("ferpa", "tutor", "uni-a")
    assert len(calls) == 2
    assert fresh.policy is not None and fresh.policy.version == 2


async def test_a_resolver_that_hangs_is_unavailable(monkeypatch):
    import asyncio

    async def resolver(plugin, tenant):
        await asyncio.sleep(5)

    monkeypatch.setattr(rp, "RESOLVER_TIMEOUT_SECONDS", 0.05)
    register_records_policy_resolver("ferpa", resolver)
    assert (
        await resolve_records_policy("ferpa", "tutor", "uni-a")
    ).status is PolicyStatus.UNAVAILABLE


async def test_unregistering_the_resolver_forgets_it_and_what_it_said():
    async def resolver(plugin, tenant):
        return _policy(tenant, plugin)

    register_records_policy_resolver("ferpa", resolver)
    await resolve_records_policy("ferpa", "tutor", "uni-a")
    unregister_records_policy_resolver("ferpa")
    assert (
        await resolve_records_policy("ferpa", "tutor", "uni-a")
    ).status is PolicyStatus.ABSENT


def test_a_destination_is_matched_by_provider_and_optionally_host():
    any_host = EgressDestination(
        provider="anthropic", approved_by="dpo", approved_at=NOW
    )
    pinned = EgressDestination(
        provider="vllm", host="gpu.uni.edu", approved_by="dpo", approved_at=NOW
    )
    policy = _policy(egress=(any_host, pinned))
    assert policy.approves("Anthropic", None)
    assert policy.approves("anthropic", "api.anthropic.com")
    assert policy.approves("vllm", "GPU.uni.edu")
    assert not policy.approves("vllm", "elsewhere.example")
    assert not policy.approves("openai", None)
    assert not _policy().approves("anthropic", None)  # no destination: nothing leaves


def test_the_policy_is_frozen_and_bounded():
    policy = _policy()
    with pytest.raises(Exception):
        policy.version = 2  # type: ignore[misc]
    with pytest.raises(ValueError):
        _policy(access_window_days=0)
    with pytest.raises(ValueError):
        _policy(access_window_days=400)


def test_consumers_are_listed_by_regime():
    register_policy_consumer("tutor", "ferpa")
    register_policy_consumer("curricula", "ferpa")
    register_policy_consumer("clinic", "hipaa")
    assert [c.plugin for c in registered_policy_consumers("ferpa")] == [
        "tutor",
        "curricula",
    ]
    assert len(registered_policy_consumers()) == 3


async def test_an_invalidation_that_overtakes_a_resolution_is_not_overwritten():
    """A change announced while the resolver is answering must win.

    The answer in flight began before the change; writing it back would keep a
    withdrawn policy alive for the length of the cache.
    """
    import asyncio

    started = asyncio.Event()
    release = asyncio.Event()
    current = {"policy": _policy(version=1)}
    asked: list[int] = []

    async def resolver(plugin, tenant):
        asked.append(current["policy"].version if current["policy"] else 0)
        answer = current["policy"]
        started.set()
        if len(asked) == 1:
            await release.wait()  # the first answer is slow, and predates the change
        return answer

    register_records_policy_resolver("ferpa", resolver)
    task = asyncio.create_task(resolve_records_policy("ferpa", "tutor", "uni-a"))
    await started.wait()

    current["policy"] = _policy(version=2)  # the institution changes the assignment
    invalidate_records_policy("ferpa", "tutor", "uni-a")
    release.set()
    result = await task

    assert result.policy is not None and result.policy.version == 2
    assert asked == [1, 2]
    # and the next call is served from what was just learnt, not the old answer
    again = await resolve_records_policy("ferpa", "tutor", "uni-a")
    assert again.policy is not None and again.policy.version == 2
    assert asked == [1, 2]


async def test_a_withdrawn_policy_is_not_resurrected_by_a_late_answer():
    import asyncio

    started = asyncio.Event()
    release = asyncio.Event()
    current: dict[str, RecordsPolicy | None] = {"policy": _policy()}
    calls = 0

    async def resolver(plugin, tenant):
        nonlocal calls
        calls += 1
        answer = current["policy"]
        if calls == 1:
            started.set()
            await release.wait()
        return answer

    register_records_policy_resolver("ferpa", resolver)
    task = asyncio.create_task(resolve_records_policy("ferpa", "tutor", "uni-a"))
    await started.wait()
    current["policy"] = None  # withdrawn
    invalidate_records_policy("ferpa")
    release.set()
    assert (await task).status is PolicyStatus.UNASSIGNED
    assert (
        await resolve_records_policy("ferpa", "tutor", "uni-a")
    ).status is PolicyStatus.UNASSIGNED
