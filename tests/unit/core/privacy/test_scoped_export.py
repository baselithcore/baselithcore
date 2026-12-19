"""A request an institution answers for its own records must not carry another's.

``export_subject_scoped`` asks only the providers that can limit themselves to
one tenant, passes the tenant explicitly, and lists the providers it left out.
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.privacy import (
    DataProviderRegistry,
    DataSubjectService,
    ScopedExportProvider,
)

pytestmark = [pytest.mark.unit]


class _Unscoped:
    name = "legacy"

    async def export(self, subject_id: str) -> Any:
        return {"every": "tenant"}

    async def erase(self, subject_id: str) -> int:
        return 0


class _Scoped(_Unscoped):
    name = "scoped"

    def __init__(self) -> None:
        self.asked: list[tuple[str, str, Any]] = []

    async def export_scoped(self, subject_id, *, tenant_id, categories=None):
        self.asked.append((subject_id, tenant_id, categories))
        return {"tenant": tenant_id}


class _Failing(_Scoped):
    name = "failing"

    async def export_scoped(self, subject_id, *, tenant_id, categories=None):
        raise RuntimeError("row 17 holds alice@example.com")


def test_the_protocol_is_recognised_by_its_method():
    assert isinstance(_Scoped(), ScopedExportProvider)
    assert not isinstance(_Unscoped(), ScopedExportProvider)


async def test_only_scoped_providers_are_asked_and_the_rest_are_listed():
    registry = DataProviderRegistry()
    scoped = _Scoped()
    registry.register(scoped)
    registry.register(_Unscoped())
    bundle = await DataSubjectService(registry).export_subject_scoped(
        "s1", tenant_id="uni-a", categories={"attempts"}
    )
    assert bundle.data == {"scoped": {"tenant": "uni-a"}}
    assert bundle.skipped == ["legacy"]
    assert scoped.asked == [("s1", "uni-a", {"attempts"})]


async def test_a_failing_provider_is_marked_and_never_quotes_its_error():
    registry = DataProviderRegistry()
    registry.register(_Failing())
    bundle = await DataSubjectService(registry).export_subject_scoped(
        "s1", tenant_id="uni-a"
    )
    assert bundle.data == {"failing": {"error": "export_failed"}}
    assert "alice" not in bundle.model_dump_json()


async def test_the_unscoped_export_is_unchanged():
    registry = DataProviderRegistry()
    registry.register(_Unscoped())
    bundle = await DataSubjectService(registry).export_subject("s1")
    assert bundle.data == {"legacy": {"every": "tenant"}}
    assert bundle.skipped == []
