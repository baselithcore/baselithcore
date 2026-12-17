"""Destruction holds: the one question an erasure asks before it destroys.

Three answers matter and must not be confused: no source registered (nothing can
be held, behaviour unchanged), a source that answered, and a source that did not
(everything is held, because an institution that cannot tell whether a request
is open must not destroy what it is about).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from baselith.core.privacy import (
    DataProviderRegistry,
    DataSubjectService,
    DestructionHold,
    HoldQuery,
    HoldStatus,
    active_holds,
    register_hold_source,
    registered_hold_sources,
    unregister_hold_source,
)
from baselith.core.privacy import holds as holds_module

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _no_sources():
    for name in registered_hold_sources():
        unregister_hold_source(name)
    yield
    for name in registered_hold_sources():
        unregister_hold_source(name)


def _hold(
    subject: str = "s1", tenant: str = "uni-a", hold_id: str = "h1"
) -> DestructionHold:
    return DestructionHold(hold_id, tenant, subject, "ferpa.inspection")


class _Provider:
    name = "plug"

    def __init__(self) -> None:
        self.erased: list[str] = []

    async def export(self, subject_id: str) -> Any:
        return {}

    async def erase(self, subject_id: str) -> int:
        self.erased.append(subject_id)
        return 3


async def test_no_source_means_nothing_is_held():
    report = await active_holds(subject_id="s1")
    assert report.status is HoldStatus.NONE
    assert not report.blocks("s1")
    assert not report.unavailable


async def test_a_source_answers_for_its_subject_only():
    async def source(query: HoldQuery):
        return [_hold("s1"), _hold("s2", hold_id="h2")]

    register_hold_source("ferpa", source)
    report = await active_holds(subject_id="s1")
    assert report.status is HoldStatus.OK
    assert report.hold_ids == ("h1",)  # a source that over-returns is filtered
    assert report.blocks("s1")
    assert not report.blocks("s2")


async def test_holds_are_scoped_by_tenant():
    async def source(query: HoldQuery):
        return [_hold("s1", "uni-a"), _hold("s1", "uni-b", "h2")]

    register_hold_source("ferpa", source)
    report = await active_holds(tenant_id="uni-a")
    assert report.subjects("uni-a") == {"s1"}
    assert report.subjects("uni-b") == frozenset()
    assert report.blocks("s1", "uni-a")
    assert not report.blocks("s1", "uni-c")


async def test_a_failing_source_blocks_everything():
    async def source(query: HoldQuery):
        raise RuntimeError("relation does not exist: secret-table")

    register_hold_source("ferpa", source)
    report = await active_holds(subject_id="anyone")
    assert report.unavailable
    assert report.blocks("anyone")
    assert report.blocks("someone-else", "any-tenant")


async def test_a_source_that_never_answers_blocks_everything(monkeypatch):
    monkeypatch.setattr(holds_module, "SOURCE_TIMEOUT_SECONDS", 0.05)

    async def source(query: HoldQuery):
        await asyncio.sleep(5)
        return []

    register_hold_source("ferpa", source)
    report = await active_holds(subject_id="s1")
    assert report.unavailable


async def test_one_failing_source_among_several_still_blocks():
    async def good(query: HoldQuery):
        return []

    async def bad(query: HoldQuery):
        raise RuntimeError("down")

    register_hold_source("one", good)
    register_hold_source("two", bad)
    assert (await active_holds(subject_id="s1")).unavailable


async def test_unregistering_restores_the_unchanged_behaviour():
    async def source(query: HoldQuery):
        return [_hold()]

    register_hold_source("ferpa", source)
    unregister_hold_source("ferpa")
    assert (await active_holds(subject_id="s1")).status is HoldStatus.NONE


async def test_erasure_without_a_source_is_what_it_always_was():
    provider = _Provider()
    registry = DataProviderRegistry()
    registry.register(provider)
    report = await DataSubjectService(registry).erase_subject("s1")
    assert report.erased == {"plug": 3}
    assert report.complete and not report.deferred


async def test_a_hold_stops_the_erasure_before_any_provider_is_reached():
    async def source(query: HoldQuery):
        return [_hold("s1")]

    register_hold_source("ferpa", source)
    provider = _Provider()
    registry = DataProviderRegistry()
    registry.register(provider)
    report = await DataSubjectService(registry).erase_subject("s1")
    assert provider.erased == []
    assert report.held == ["h1"]
    assert report.deferred and not report.complete
    assert report.erased == {}


async def test_a_hold_on_someone_else_does_not_stop_the_erasure():
    async def source(query: HoldQuery):
        return [_hold("other")]

    register_hold_source("ferpa", source)
    provider = _Provider()
    registry = DataProviderRegistry()
    registry.register(provider)
    report = await DataSubjectService(registry).erase_subject("s1")
    assert provider.erased == ["s1"]
    assert report.complete


async def test_an_unreadable_hold_source_stops_the_erasure():
    async def source(query: HoldQuery):
        raise RuntimeError("down")

    register_hold_source("ferpa", source)
    provider = _Provider()
    registry = DataProviderRegistry()
    registry.register(provider)
    report = await DataSubjectService(registry).erase_subject("s1")
    assert provider.erased == []
    assert report.hold_check_failed and report.deferred
    assert report.held == []


async def test_the_deferral_is_audited_as_unsuccessful(monkeypatch):
    from baselith.core.privacy import service as service_module

    calls: list[dict[str, Any]] = []

    class _Spy:
        async def log(self, event_type: Any, **fields: Any) -> None:
            calls.append(fields)

    monkeypatch.setattr(service_module, "get_audit_logger", lambda: _Spy())

    async def source(query: HoldQuery):
        return [_hold("s1")]

    register_hold_source("ferpa", source)
    await DataSubjectService(DataProviderRegistry()).erase_subject("s1")
    assert calls[-1]["action"] == "erase_deferred"
    assert calls[-1]["success"] is False
    assert calls[-1]["details"]["held"] == ["h1"]
