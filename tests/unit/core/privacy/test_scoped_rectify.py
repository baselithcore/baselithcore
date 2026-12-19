"""A decision an institution takes for its own records reaches one provider, one tenant.

``rectify_subject_scoped`` addresses providers by name with a change only that
provider understands, passes the tenant explicitly, and never reports a failure
or a provider that could not comply as "zero records changed".
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.privacy import (
    DataProviderRegistry,
    DataSubjectService,
    DictDataProvider,
    ScopedRectificationProvider,
)

pytestmark = [pytest.mark.unit]


class _Plain:
    name = "plain"

    async def export(self, subject_id: str) -> Any:
        return {}

    async def erase(self, subject_id: str) -> int:
        return 0


class _Scoped(_Plain):
    name = "scoped"

    def __init__(self, changed: int = 1) -> None:
        self.asked: list[tuple[str, dict[str, Any], str]] = []
        self._changed = changed

    async def rectify_scoped(self, subject_id, corrections, *, tenant_id):
        self.asked.append((subject_id, corrections, tenant_id))
        return self._changed


class _Failing(_Scoped):
    name = "failing"

    async def rectify_scoped(self, subject_id, corrections, *, tenant_id):
        raise RuntimeError("row 3 holds alice@example.com")


def _service(*providers: Any) -> DataSubjectService:
    registry = DataProviderRegistry()
    for provider in providers:
        registry.register(provider)
    return DataSubjectService(registry)


def test_the_protocol_is_recognised_by_its_method():
    assert isinstance(_Scoped(), ScopedRectificationProvider)
    assert not isinstance(_Plain(), ScopedRectificationProvider)


async def test_only_the_named_provider_is_asked_with_its_own_change_and_the_tenant():
    scoped, other = _Scoped(changed=2), _Scoped()
    other.name = "other"
    report = await _service(scoped, other).rectify_subject_scoped(
        "s1", {"scoped": {"record": "q1", "action": "rescore"}}, tenant_id="uni-a"
    )
    assert scoped.asked == [("s1", {"record": "q1", "action": "rescore"}, "uni-a")]
    assert other.asked == []
    assert report.rectified == {"scoped": 2}
    assert report.total == 2
    assert report.unsupported == [] and report.failed == []
    assert report.complete


async def test_a_provider_that_cannot_limit_itself_is_unsupported_not_zero():
    report = await _service(_Plain()).rectify_subject_scoped(
        "s1", {"plain": {"x": 1}}, tenant_id="uni-a"
    )
    assert report.unsupported == ["plain"]
    assert report.rectified == {}
    assert not report.complete


async def test_a_name_nobody_registered_is_unsupported_too():
    report = await _service(_Scoped()).rectify_subject_scoped(
        "s1", {"missing": {"x": 1}}, tenant_id="uni-a"
    )
    assert report.unsupported == ["missing"]


async def test_a_failure_is_listed_and_never_quotes_its_error_or_reads_as_zero():
    report = await _service(_Failing(), _Scoped()).rectify_subject_scoped(
        "s1", {"failing": {"x": 1}, "scoped": {"y": 2}}, tenant_id="uni-a"
    )
    assert report.failed == ["failing"]
    assert "failing" not in report.rectified
    assert report.rectified == {"scoped": 1}
    assert not report.complete
    assert "alice" not in report.model_dump_json()


async def test_the_caller_dict_is_not_handed_to_the_provider_by_reference():
    scoped = _Scoped()
    change = {"record": "q1"}
    await _service(scoped).rectify_subject_scoped(
        "s1", {"scoped": change}, tenant_id="uni-a"
    )
    scoped.asked[0][1]["record"] = "mutated"
    assert change == {"record": "q1"}


async def test_the_audit_names_fields_and_never_values(monkeypatch):
    seen: list[dict[str, Any]] = []

    class _Audit:
        async def log(self, *args: Any, **kwargs: Any) -> None:
            seen.append(kwargs)

    monkeypatch.setattr(
        "baselith.core.privacy.service.get_audit_logger", lambda: _Audit()
    )
    await _service(_Scoped()).rectify_subject_scoped(
        "s1", {"scoped": {"note": "alice@example.com"}}, tenant_id="uni-a"
    )
    assert seen[0]["tenant_id"] == "uni-a"
    assert seen[0]["action"] == "rectify_scoped"
    assert seen[0]["details"]["providers"] == {"scoped": ["note"]}
    assert "alice" not in repr(seen[0])


async def test_the_flat_rectify_now_lists_a_failure_beside_its_zero():
    class _Boom(DictDataProvider):
        async def rectify(self, subject_id, corrections):
            raise RuntimeError("down")

    ok = DictDataProvider("ok")
    ok.add("s1", {"name": "A"})
    registry = DataProviderRegistry()
    registry.register(ok)
    registry.register(_Boom("boom"))
    report = await DataSubjectService(registry).rectify_subject("s1", {"name": "B"})
    assert report.rectified == {"ok": 1, "boom": 0}
    assert report.failed == ["boom"]
