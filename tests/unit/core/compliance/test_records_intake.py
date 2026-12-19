"""The records-request intake seam: a person asks to see their records, through a plugin.

What the seam has to keep true: the institution is never the caller's to name, a
register that cannot answer is an error and never a receipt, and the person sees
only what they are entitled to see about their own request.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import UTC, datetime, timedelta

import pytest

from baselith.core.compliance import (
    IntakeUnavailable,
    RecordsRequestReceipt,
    records_intake_available,
    records_requests_of,
    register_records_intake,
    registered_records_intakes,
    submit_records_request,
    unregister_records_intake,
)
from baselith.core.compliance import records_intake as ri
from baselith.core.context import reset_tenant_context, set_tenant_context

pytestmark = [pytest.mark.unit]

NOW = datetime(2026, 12, 15, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _clean():
    ri.reset_records_intake()
    token = set_tenant_context("uni-a")
    yield
    reset_tenant_context(token)
    ri.reset_records_intake()


def _receipt(**kw) -> RecordsRequestReceipt:
    base = {
        "request_id": "r1",
        "regime": "ferpa",
        "status": "received",
        "is_open": True,
        "received_at": NOW,
        "due_at": NOW + timedelta(days=45),
    }
    base.update(kw)
    return RecordsRequestReceipt(**base)


class _Intake:
    """A register that remembers what it was asked."""

    def __init__(self, receipts=(), error: Exception | None = None):
        self.calls: list[tuple] = []
        self.receipts = list(receipts)
        self.error = error

    async def submit(self, tenant_id, subject_id, *, channel, actor):
        self.calls.append(("submit", tenant_id, subject_id, channel, actor))
        if self.error:
            raise self.error
        return _receipt()

    async def requests_of(self, tenant_id, subject_id):
        self.calls.append(("requests_of", tenant_id, subject_id))
        if self.error:
            raise self.error
        return self.receipts


async def test_without_an_intake_nothing_can_be_submitted():
    assert not records_intake_available("ferpa")
    with pytest.raises(IntakeUnavailable) as err:
        await submit_records_request("ferpa", "u1", channel="tutor", actor="u1")
    assert err.value.reason == "no_intake"
    with pytest.raises(IntakeUnavailable):
        await records_requests_of("ferpa", "u1")


async def test_the_institution_is_the_callers_tenant_and_never_an_argument():
    intake = _Intake()
    register_records_intake("ferpa", intake)
    await submit_records_request("ferpa", "u1", channel="tutor", actor="u1")
    await records_requests_of("ferpa", "u1")
    assert [c[1] for c in intake.calls] == ["uni-a", "uni-a"]
    for fn in (submit_records_request, records_requests_of):
        assert "tenant_id" not in inspect.signature(fn).parameters


async def test_a_submission_reaches_the_register_with_who_asked_and_from_where():
    intake = _Intake()
    register_records_intake("ferpa", intake)
    receipt = await submit_records_request(
        "ferpa", " u1 ", channel="  tutor ", actor="u1"
    )
    assert intake.calls == [("submit", "uni-a", "u1", "tutor", "u1")]
    assert receipt.request_id == "r1"


async def test_a_long_channel_is_cut_and_a_bad_subject_never_reaches_the_register():
    intake = _Intake()
    register_records_intake("ferpa", intake)
    await submit_records_request("ferpa", "u1", channel="x" * 500, actor="u1")
    assert len(intake.calls[0][3]) == ri.CHANNEL_MAX
    intake.calls.clear()
    for bad in ("", "   ", "u" * (ri.SUBJECT_MAX + 1)):
        with pytest.raises(ValueError):
            await submit_records_request("ferpa", bad, channel="tutor", actor="x")
        with pytest.raises(ValueError):
            await records_requests_of("ferpa", bad)
    assert intake.calls == []


async def test_a_register_that_raises_is_unavailable_and_its_message_is_not_kept(
    caplog,
):
    register_records_intake("ferpa", _Intake(error=RuntimeError("row for jane doe")))
    with caplog.at_level(logging.ERROR):
        with pytest.raises(IntakeUnavailable) as err:
            await submit_records_request("ferpa", "u1", channel="tutor", actor="u1")
    assert err.value.reason == "failed"
    assert "jane" not in str(err.value) + caplog.text


async def test_a_register_that_does_not_answer_in_time_is_unavailable(monkeypatch):
    class _Slow(_Intake):
        async def submit(self, *a, **k):
            await asyncio.sleep(1)

    monkeypatch.setattr(ri, "INTAKE_TIMEOUT_SECONDS", 0.01)
    register_records_intake("ferpa", _Slow())
    with pytest.raises(IntakeUnavailable) as err:
        await submit_records_request("ferpa", "u1", channel="tutor", actor="u1")
    assert err.value.reason == "timeout"


async def test_listing_failures_are_unavailable_too():
    register_records_intake("ferpa", _Intake(error=RuntimeError("boom")))
    with pytest.raises(IntakeUnavailable):
        await records_requests_of("ferpa", "u1")


async def test_a_person_is_listed_at_most_a_bounded_number_of_requests():
    many = [_receipt(request_id=f"r{i}") for i in range(ri.LIST_LIMIT + 20)]
    register_records_intake("ferpa", _Intake(receipts=many))
    listed = await records_requests_of("ferpa", "u1")
    assert isinstance(listed, tuple)
    assert [r.request_id for r in listed] == [f"r{i}" for i in range(ri.LIST_LIMIT)]


async def test_a_regime_without_an_intake_is_not_served_by_another_regimes():
    register_records_intake("ferpa", _Intake())
    assert records_intake_available("ferpa")
    assert not records_intake_available("other")
    with pytest.raises(IntakeUnavailable):
        await submit_records_request("other", "u1", channel="tutor", actor="u1")


def test_registering_replaces_and_unregistering_forgets():
    first, second = _Intake(), _Intake()
    register_records_intake("ferpa", first)
    register_records_intake("ferpa", second)
    assert registered_records_intakes() == ("ferpa",)
    assert ri._INTAKES["ferpa"] is second
    unregister_records_intake("ferpa")
    unregister_records_intake("ferpa")
    assert registered_records_intakes() == ()


def test_a_receipt_shows_the_person_their_request_and_nothing_the_office_wrote():
    out = _receipt(
        identity_confirmed=True, closed_at=NOW + timedelta(days=2), already_open=True
    ).to_dict()
    assert set(out) == {
        "request_id",
        "regime",
        "status",
        "is_open",
        "received_at",
        "due_at",
        "overdue",
        "identity_confirmed",
        "closed_at",
        "already_open",
    }
    assert out["closed_at"] == (NOW + timedelta(days=2)).isoformat()
    assert _receipt().to_dict()["closed_at"] is None
