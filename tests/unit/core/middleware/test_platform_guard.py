"""Deployment-wide routes are limited to platform-tenant credentials.

``require_admin`` checks the *role*; a JWT/OIDC admin bound to tenant ``acme``
passed it on plugin management, the Backstage export, indexing and the status
page, all of which act on the whole deployment. The platform dependencies run
the role gate and then require the platform tenant.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from baselith.core.auth.types import AuthRole, AuthUser
from baselith.core.config import override_config
from baselith.core.config.platform_tenant import PlatformConfig
from baselith.core.middleware import security
from baselith.core.middleware._security_metrics import SECURITY_EVENTS
from baselith.core.middleware.platform_guard import (
    platform_admin,
    platform_admin_or_job,
    require_platform_admin,
    require_platform_admin_or_job,
    require_platform_user,
)
from baselith.core.middleware.security import (
    SecurityManager,
    require_admin,
    require_admin_or_job,
)


def _user(
    tenant: str = "default",
    roles: set[AuthRole] | None = None,
    user_id: str = "alice",
) -> AuthUser:
    return AuthUser(user_id=user_id, tenant_id=tenant, roles=roles or {AuthRole.ADMIN})


@pytest.fixture
def auth_as(mock_security_config: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Run requests through the real ``enforce_auth`` as a chosen principal."""
    with patch(
        "baselith.core.middleware.rate_limiter.create_redis_client"
    ) as redis_factory:
        redis_factory.return_value = MagicMock()
        manager = SecurityManager(mock_security_config)
    manager.rate_limiter.check = AsyncMock()
    manager.rate_limiter.charge_pair = AsyncMock(return_value="admitted")
    monkeypatch.setattr(security, "_security_manager", manager)

    holder: dict[str, AuthUser] = {}
    auth = MagicMock()

    async def _authenticate(_header: str | None) -> AuthUser:
        return holder["user"]

    auth.authenticate = _authenticate
    monkeypatch.setattr("baselith.core.auth.manager.get_auth_manager", lambda: auth)

    def _set(user: AuthUser) -> None:
        holder["user"] = user

    return _set


def _app(*dependencies: Any) -> FastAPI:
    app = FastAPI()

    for index, dependency in enumerate(dependencies):

        @app.get(f"/r{index}", dependencies=[Depends(dependency)])
        async def _route() -> dict[str, bool]:
            return {"ok": True}

    return app


def _get(client: TestClient, path: str = "/r0") -> Any:
    return client.get(path, headers={"Authorization": "Bearer token"})


class TestTenantBoundAdmin:
    @pytest.mark.parametrize(
        "dependency",
        [require_platform_admin, platform_admin("plugin management")],
    )
    def test_an_admin_of_another_tenant_is_refused(
        self, auth_as: Any, dependency: Any
    ) -> None:
        auth_as(_user("acme"))
        response = _get(TestClient(_app(dependency)))
        assert response.status_code == 403
        assert "platform-level credentials" in response.json()["detail"]

    @pytest.mark.parametrize(
        "dependency",
        [require_platform_admin_or_job, platform_admin_or_job("indexing")],
    )
    def test_an_admin_of_another_tenant_is_refused_on_the_job_variant(
        self, auth_as: Any, dependency: Any
    ) -> None:
        auth_as(_user("acme"))
        assert _get(TestClient(_app(dependency))).status_code == 403

    def test_the_refusal_names_the_surface_and_never_a_tenant(
        self, auth_as: Any
    ) -> None:
        auth_as(_user("acme"))
        detail = _get(TestClient(_app(platform_admin("plugin management")))).json()[
            "detail"
        ]
        assert detail.startswith("plugin management spans every tenant")
        assert "acme" not in detail
        assert "default" not in detail

    def test_the_old_role_only_gate_admitted_the_same_token(self, auth_as: Any) -> None:
        """What the platform gate closes: ``require_admin`` alone said yes."""
        auth_as(_user("acme"))
        assert _get(TestClient(_app(require_admin))).status_code == 200


class TestPlatformTenantAdmin:
    def test_an_admin_of_the_default_tenant_passes(self, auth_as: Any) -> None:
        auth_as(_user("default"))
        assert _get(TestClient(_app(require_platform_admin))).status_code == 200

    def test_an_api_key_admin_passes(self, auth_as: Any) -> None:
        """Config API keys carry the ``AuthUser`` default tenant."""
        auth_as(AuthUser(user_id="admin-api", roles={AuthRole.ADMIN, AuthRole.USER}))
        assert _get(TestClient(_app(require_platform_admin))).status_code == 200

    def test_a_job_credential_passes_the_job_variant(self, auth_as: Any) -> None:
        auth_as(_user("default", {AuthRole.SERVICE}, "job-service"))
        client = TestClient(_app(require_platform_admin_or_job, require_platform_admin))
        assert _get(client, "/r0").status_code == 200
        # The role gate still decides who may call: a job key is no admin.
        assert _get(client, "/r1").status_code == 403

    def test_a_non_admin_is_refused_by_the_role_gate_first(self, auth_as: Any) -> None:
        auth_as(_user("default", {AuthRole.USER}))
        assert _get(TestClient(_app(require_platform_admin))).status_code == 403


class TestDedicatedPlatformTenant:
    def test_a_default_bound_admin_holds_no_platform_power(self, auth_as: Any) -> None:
        auth_as(_user("default"))
        with override_config(PlatformConfig(platform_tenant_id="platform")):
            assert _get(TestClient(_app(require_platform_admin))).status_code == 403

    def test_a_platform_bound_admin_passes(self, auth_as: Any) -> None:
        auth_as(_user("platform"))
        with override_config(PlatformConfig(platform_tenant_id="platform")):
            assert _get(TestClient(_app(require_platform_admin))).status_code == 200

    def test_a_tenant_admin_is_still_refused(self, auth_as: Any) -> None:
        auth_as(_user("acme"))
        with override_config(PlatformConfig(platform_tenant_id="platform")):
            assert _get(TestClient(_app(require_platform_admin))).status_code == 403

    def test_the_reserved_system_tenant_is_refused_before_the_platform_check(
        self, auth_as: Any
    ) -> None:
        auth_as(_user("system"))
        with override_config(PlatformConfig(platform_tenant_id="platform")):
            response = _get(TestClient(_app(require_platform_admin)))
        assert response.status_code == 403
        assert "reserved tenant" in response.json()["detail"]


class TestRefusalIsRecorded:
    def test_the_refusal_is_metered(self, auth_as: Any) -> None:
        auth_as(_user("acme"))
        counter = SECURITY_EVENTS.labels(reason="platform_only")
        before = counter._value.get()
        _get(TestClient(_app(require_platform_admin)))
        assert counter._value.get() == before + 1

    def test_the_refusal_writes_one_audit_row_naming_the_surface(
        self, auth_as: Any, sink: Any
    ) -> None:
        auth_as(_user("acme", user_id="mallory"))
        _get(TestClient(_app(platform_admin("the Backstage export"))))
        rows = [e for e in sink.events if e.action == "platform_only"]
        assert len(rows) == 1
        assert rows[0].user_id == "mallory"
        assert rows[0].tenant_id == "acme"
        assert rows[0].success is False
        assert rows[0].details == {"surface": "the Backstage export"}

    def test_a_polling_client_cannot_flood_the_audit_trail(
        self, auth_as: Any, sink: Any
    ) -> None:
        auth_as(_user("acme"))
        manager = security.get_security_manager()
        manager.rate_limiter.charge_pair = AsyncMock(return_value="first_over")
        client = TestClient(_app(require_platform_admin))
        for _ in range(5):
            assert _get(client).status_code == 403
        assert [e for e in sink.events if e.action == "platform_only"] == []


class TestGateReplacedByTheApplication:
    """A route test (or an SSO gateway) that replaces ``require_admin``."""

    def test_an_override_without_a_principal_is_the_authority(self) -> None:
        app = _app(require_platform_admin, require_platform_admin_or_job)
        app.dependency_overrides[require_admin] = lambda: "admin"
        app.dependency_overrides[require_admin_or_job] = lambda: "admin"
        client = TestClient(app)
        assert client.get("/r0").status_code == 200
        assert client.get("/r1").status_code == 200

    def test_an_override_that_binds_a_principal_is_still_checked(self) -> None:
        app = _app(require_platform_admin)

        async def gate(request: Request) -> str:
            request.state.user = _user("acme")
            return "admin"

        app.dependency_overrides[require_admin] = gate
        assert TestClient(app).get("/r0").status_code == 403

    async def test_no_principal_and_no_override_is_refused(self) -> None:
        """The framework's own gate always binds one: its absence is not trusted."""
        dependency = platform_admin("plugin management")
        request = SimpleNamespace(
            state=SimpleNamespace(),
            app=SimpleNamespace(dependency_overrides={}),
            client=SimpleNamespace(host="203.0.113.7"),
            url=SimpleNamespace(path="/api/plugins/reload-all"),
            headers={},
        )
        with pytest.raises(HTTPException) as refused:
            await dependency(request, "admin")
        assert refused.value.status_code == 403


class TestSynchronousForm:
    def test_it_refuses_another_tenant(self) -> None:
        with pytest.raises(HTTPException) as refused:
            require_platform_user(_user("acme"), "the retention sweep")
        assert refused.value.status_code == 403
        assert refused.value.detail.startswith("the retention sweep spans every tenant")

    def test_it_admits_the_platform_tenant(self) -> None:
        require_platform_user(_user("default"), "the retention sweep")

    def test_a_refusal_is_metered_and_logged_without_the_tenant_in_the_body(
        self,
    ) -> None:
        from baselith.core.middleware import platform_guard

        counter = SECURITY_EVENTS.labels(reason="platform_only")
        before = counter._value.get()
        with (
            patch.object(platform_guard, "logger") as log,
            pytest.raises(HTTPException) as refused,
        ):
            require_platform_user(_user("acme"), "the compliance registers")
        assert counter._value.get() == before + 1
        log.warning.assert_called_once()
        assert "acme" not in refused.value.detail
