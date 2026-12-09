"""``POST /privacy/retention/sweep`` is a platform operation that must work.

The route is documented as deployment-wide, but it ran as the caller's tenant:
under row-level security it reached only the platform tenant's rows, and a
provider that raised was swallowed into a 202 "purged 0". It now enters the
system tenant scope (after the platform-credential check, never before) and
answers a sweep that could not purge with an error.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from baselith.core.api.errors import install_error_handlers
from baselith.core.auth.types import AuthRole, AuthUser
from baselith.core.context import get_current_tenant_id
from baselith.core.middleware import require_user
from baselith.core.privacy import DataProviderRegistry, DataSubjectService
from baselith.plugins.api_routers.routes import privacy as pr

pytestmark = [pytest.mark.unit]

PLATFORM_ADMIN = AuthUser(user_id="root", tenant_id="default", roles={AuthRole.ADMIN})
TENANT_ADMIN = AuthUser(user_id="acme-admin", tenant_id="acme", roles={AuthRole.ADMIN})

DRIVER_TEXT = "FATAL: password authentication failed for user retention_job"


class _AuditSpy:
    async def log(self, *_args: Any, **_fields: Any) -> None:
        return None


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


class _Healthy:
    name = "feedback"

    def __init__(self) -> None:
        self.tenants: list[str] = []

    async def purge_expired(self, older_than_seconds: int) -> int:
        self.tenants.append(get_current_tenant_id())
        return 5


class _Failing:
    name = "postgres"

    async def purge_expired(self, older_than_seconds: int) -> int:
        raise RuntimeError(DRIVER_TEXT)


def _client(user: AuthUser, service: DataSubjectService) -> TestClient:
    app = FastAPI()
    app.include_router(pr.router)
    install_error_handlers(app)

    async def fake_require_user(request: Request) -> str:
        request.state.user = user
        return user.user_id

    app.dependency_overrides[require_user] = fake_require_user
    return TestClient(app, raise_server_exceptions=False)


def _service(*providers: Any) -> DataSubjectService:
    registry = DataProviderRegistry()
    for provider in providers:
        registry.register(provider)
    return DataSubjectService(registry)


@pytest.fixture
def scope(monkeypatch: pytest.MonkeyPatch) -> _Scope:
    import baselith.core.db.connection as connection

    spy = _Scope()
    monkeypatch.setattr(connection, "system_tenant_scope", spy)
    return spy


@pytest.fixture(autouse=True)
def _audit(monkeypatch: pytest.MonkeyPatch) -> None:
    import baselith.core.privacy.service as service_module

    monkeypatch.setattr(service_module, "get_audit_logger", lambda: _AuditSpy())


def _sweep(user: AuthUser, service: DataSubjectService, monkeypatch) -> Any:
    monkeypatch.setattr(pr, "get_data_subject_service", lambda: service)
    return _client(user, service).post(
        "/privacy/retention/sweep", json={"older_than_days": 30}
    )


def test_the_sweep_runs_inside_the_system_tenant_scope(
    scope: _Scope, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _Healthy()

    response = _sweep(PLATFORM_ADMIN, _service(provider), monkeypatch)

    assert response.status_code == 202
    assert response.json()["total"] == 5
    assert (scope.entered, scope.exited) == (1, 1)


def test_the_provider_runs_as_the_system_tenant_not_the_callers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _Healthy()

    response = _sweep(PLATFORM_ADMIN, _service(provider), monkeypatch)

    assert response.status_code == 202
    assert provider.tenants == ["system"]


def test_a_tenant_bound_credential_is_refused_before_the_scope_is_entered(
    scope: _Scope, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _Healthy()

    response = _sweep(TENANT_ADMIN, _service(provider), monkeypatch)

    assert response.status_code == 403
    assert scope.entered == 0
    assert provider.tenants == []


def test_a_zero_horizon_never_reaches_the_scope(
    scope: _Scope, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pr, "get_data_subject_service", lambda: _service(_Healthy()))

    response = _client(PLATFORM_ADMIN, _service()).post(
        "/privacy/retention/sweep", json={"older_than_days": 0}
    )

    assert response.status_code == 422
    assert scope.entered == 0


def test_a_failed_provider_is_an_error_not_a_successful_purge_of_zero(
    scope: _Scope, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = _sweep(PLATFORM_ADMIN, _service(_Failing()), monkeypatch)

    assert response.status_code == 500
    body = response.json()
    assert body["code"] == "retention_sweep_failed"
    assert "postgres" in body["detail"]
    # The driver's own text (which can quote a row or a DSN) stays server-side.
    assert DRIVER_TEXT not in response.text
    assert (scope.entered, scope.exited) == (1, 1)


def test_a_partial_failure_still_says_what_the_healthy_providers_purged(
    scope: _Scope, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = _sweep(PLATFORM_ADMIN, _service(_Healthy(), _Failing()), monkeypatch)

    assert response.status_code == 500
    assert "postgres" in response.json()["detail"]
    assert "5" in response.json()["detail"]
