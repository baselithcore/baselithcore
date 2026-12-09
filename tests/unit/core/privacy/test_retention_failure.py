"""A retention sweep that could not purge is a FAILED sweep.

Under ``DB_RLS_ENABLED`` the Postgres provider resolves its session tenant from
the context, and an unbound background task has none: the checkout raised, the
service swallowed the error, and the audit trail recorded a successful sweep
that "purged 0" while expired personal data stayed stored. The sweep now runs
as the system tenant, and a provider that raises makes the report, the log, the
audit record and the metric say so.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from typing import Any

import pytest

from baselith.core import context as core_context
from baselith.core.context import get_current_tenant_id, tenant_is_bound
from baselith.core.privacy import DataProviderRegistry, DataSubjectService
from baselith.core.privacy import scheduler as scheduler_module
from baselith.core.privacy import service as service_module
from baselith.core.privacy._metrics import PRIVACY_RETENTION_SWEEPS_TOTAL
from baselith.core.privacy.scheduler import RetentionScheduler
from baselith.core.privacy.types import RetentionReport

pytestmark = [pytest.mark.unit]

SQL_TEXT = "DELETE FROM interactions WHERE user_id = 'alice@example.com'"


@contextmanager
def no_tenant():
    """Unbind the tenant contextvar (the autouse fixture binds ``default``).

    The retention task is started at boot, outside any request, so it begins
    with nothing bound.
    """
    token = core_context._tenant_context.set(None)
    try:
        yield
    finally:
        core_context._tenant_context.reset(token)


class _Recorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    def __getattr__(self, level: str) -> Any:
        def log(event: str, *_args: Any, **fields: Any) -> None:
            self.events.append((level, event, fields))

        return log


class _AuditSpy:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, dict[str, Any]]] = []

    async def log(self, event_type: Any, **fields: Any) -> None:
        self.calls.append((event_type, fields))


class _Raising:
    name = "postgres"

    async def purge_expired(self, older_than_seconds: int) -> int:
        raise RuntimeError(f"relation failed: {SQL_TEXT}")


class _Counting:
    name = "feedback"

    async def purge_expired(self, older_than_seconds: int) -> int:
        return 4


def _service(*providers: Any) -> DataSubjectService:
    registry = DataProviderRegistry()
    for provider in providers:
        registry.register(provider)
    return DataSubjectService(registry)


def _counter(outcome: str) -> float:
    return float(PRIVACY_RETENTION_SWEEPS_TOTAL.labels(outcome=outcome)._value.get())


@pytest.fixture
def audit(monkeypatch: pytest.MonkeyPatch) -> _AuditSpy:
    spy = _AuditSpy()
    monkeypatch.setattr(service_module, "get_audit_logger", lambda: spy)
    return spy


class TestFailedProviderIsAFailedSweep:
    async def test_the_report_names_the_provider_and_is_not_complete(
        self, audit: _AuditSpy
    ) -> None:
        report = await _service(_Raising(), _Counting()).purge_expired(100)

        assert report.failed == {"postgres": "RuntimeError"}
        assert report.complete is False
        # What the healthy provider purged is still reported.
        assert report.purged == {"feedback": 4}
        assert report.total == 4

    async def test_a_clean_sweep_is_complete(self, audit: _AuditSpy) -> None:
        report = await _service(_Counting()).purge_expired(100)

        assert report.failed == {}
        assert report.complete is True

    async def test_the_audit_record_is_a_failure_and_names_who_failed(
        self, audit: _AuditSpy
    ) -> None:
        await _service(_Raising()).purge_expired(100)

        ((event_type, fields),) = audit.calls
        assert event_type is service_module.AuditEventType.PRIVACY_RETENTION
        assert fields["success"] is False
        assert fields["details"]["failed"] == {"postgres": "RuntimeError"}
        assert fields["details"]["total"] == 0

    async def test_the_audit_record_of_a_clean_sweep_is_a_success(
        self, audit: _AuditSpy
    ) -> None:
        await _service(_Counting()).purge_expired(100)

        ((_event_type, fields),) = audit.calls
        assert fields["success"] is True
        assert fields["details"]["failed"] == {}

    async def test_the_audit_record_carries_no_driver_text(
        self, audit: _AuditSpy
    ) -> None:
        """An exception message can quote the row it failed on."""
        await _service(_Raising()).purge_expired(100)

        assert "alice@example.com" not in repr(audit.calls)

    async def test_a_failed_sweep_is_logged_at_error_level(
        self, audit: _AuditSpy, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorder = _Recorder()
        monkeypatch.setattr(service_module, "logger", recorder)

        await _service(_Raising()).purge_expired(100)

        levels = {level for level, _event, _fields in recorder.events}
        assert "error" in levels
        assert not any(
            level == "info" and "retention sweep" in event
            for level, event, _fields in recorder.events
        )

    async def test_the_metric_counts_a_failed_and_a_clean_sweep(
        self, audit: _AuditSpy
    ) -> None:
        failed, ok = _counter("failed"), _counter("ok")

        await _service(_Raising()).purge_expired(100)
        await _service(_Counting()).purge_expired(100)

        assert _counter("failed") == failed + 1
        assert _counter("ok") == ok + 1


class _Scope:
    """Spy standing in for ``system_tenant_scope``."""

    def __init__(self) -> None:
        self.entered = 0
        self.exited = 0

    @contextmanager
    def __call__(self):
        self.entered += 1
        try:
            yield
        finally:
            self.exited += 1


class TestSchedulerRunsAsTheSystemTenant:
    async def _one_sweep(
        self, monkeypatch: pytest.MonkeyPatch, service: Any
    ) -> RetentionScheduler:
        done = asyncio.Event()
        real_purge = service.purge_expired

        async def purge_expired(seconds: int) -> RetentionReport:
            try:
                return await real_purge(seconds)
            finally:
                done.set()

        service.purge_expired = purge_expired
        monkeypatch.setattr(
            scheduler_module, "get_data_subject_service", lambda: service
        )
        scheduler = RetentionScheduler(retention_seconds=100, interval_seconds=3600)
        with no_tenant():
            scheduler.start()
        await asyncio.wait_for(done.wait(), timeout=2.0)
        # Let the loop log the outcome before it is cancelled.
        await asyncio.sleep(0)
        await scheduler.stop()
        return scheduler

    async def test_the_scope_is_entered_around_the_sweep(
        self, monkeypatch: pytest.MonkeyPatch, audit: _AuditSpy
    ) -> None:
        import baselith.core.db.connection as connection

        scope = _Scope()
        monkeypatch.setattr(connection, "system_tenant_scope", scope)
        seen: list[tuple[int, int]] = []

        class _Provider:
            name = "probe"

            async def purge_expired(self, older_than_seconds: int) -> int:
                seen.append((scope.entered, scope.exited))
                return 0

        await self._one_sweep(monkeypatch, _service(_Provider()))

        assert seen == [(1, 0)], "the provider must run while the scope is open"
        assert (scope.entered, scope.exited) == (1, 1)

    async def test_the_provider_sees_the_system_tenant_not_an_unbound_context(
        self, monkeypatch: pytest.MonkeyPatch, audit: _AuditSpy
    ) -> None:
        seen: list[tuple[bool, str]] = []

        class _Provider:
            name = "probe"

            async def purge_expired(self, older_than_seconds: int) -> int:
                seen.append((tenant_is_bound(), get_current_tenant_id()))
                return 0

        await self._one_sweep(monkeypatch, _service(_Provider()))

        assert seen == [(True, "system")]
        # The task bound it for itself; the caller's context is untouched.
        assert get_current_tenant_id() == "default"

    async def test_under_rls_an_unbound_checkout_raises_and_the_scope_fixes_it(
        self, monkeypatch: pytest.MonkeyPatch, audit: _AuditSpy
    ) -> None:
        """The provider's checkout resolves its tenant exactly like this."""
        from baselith.core.context import TenantContextError
        from baselith.core.db import connection

        monkeypatch.setattr(connection, "DB_RLS_ENABLED", True)
        resolved: list[str] = []

        class _Provider:
            name = "postgres"

            async def purge_expired(self, older_than_seconds: int) -> int:
                resolved.append(connection._current_tenant_for_session())
                return 7

        # Outside the scope (the old behaviour) the checkout refuses.
        with no_tenant(), pytest.raises(TenantContextError):
            connection._current_tenant_for_session()

        await self._one_sweep(monkeypatch, _service(_Provider()))

        assert resolved == ["system"]

    async def test_a_failed_provider_is_logged_as_a_failed_sweep(
        self, monkeypatch: pytest.MonkeyPatch, audit: _AuditSpy
    ) -> None:
        recorder = _Recorder()
        monkeypatch.setattr(scheduler_module, "logger", recorder)

        await self._one_sweep(monkeypatch, _service(_Raising()))

        events = [(level, event) for level, event, _ in recorder.events]
        assert ("error", "privacy_retention_sweep_failed") in events
        assert ("info", "privacy_retention_sweep_done") not in events
        (failed,) = [
            f for _, e, f in recorder.events if e == "privacy_retention_sweep_failed"
        ]
        assert failed["extra"]["failed"] == {"postgres": "RuntimeError"}

    async def test_a_clean_sweep_is_still_logged_as_done(
        self, monkeypatch: pytest.MonkeyPatch, audit: _AuditSpy
    ) -> None:
        recorder = _Recorder()
        monkeypatch.setattr(scheduler_module, "logger", recorder)

        await self._one_sweep(monkeypatch, _service(_Counting()))

        events = [(level, event) for level, event, _ in recorder.events]
        assert ("info", "privacy_retention_sweep_done") in events
        assert ("error", "privacy_retention_sweep_failed") not in events

    async def test_a_sweep_that_raises_outright_is_counted_as_an_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        before = _counter("error")
        done = asyncio.Event()

        class _Broken:
            async def purge_expired(self, seconds: int) -> RetentionReport:
                done.set()
                raise RuntimeError("db down")

        monkeypatch.setattr(
            scheduler_module, "get_data_subject_service", lambda: _Broken()
        )
        scheduler = RetentionScheduler(retention_seconds=100, interval_seconds=3600)
        scheduler.start()
        await asyncio.wait_for(done.wait(), timeout=2.0)
        await asyncio.sleep(0.01)
        await scheduler.stop()

        assert _counter("error") == before + 1
