"""Every route of the deployment-wide groups refuses a tenant-bound admin.

The groups act on the whole deployment (plugin management, the plugin update
router, the Backstage export, indexing, the status page) yet were gated on the
role alone, so a JWT/OIDC token with ``roles: ["admin"]`` and ``tenant_id: "acme"``
could disable a plugin for every tenant or publish the catalog. The test walks
the routers instead of listing paths, so a route added to a group later is held
to the rule too.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from baselith.core.auth.types import AuthRole, AuthUser
from baselith.core.middleware.security import require_admin, require_admin_or_job
from baselith.core.plugin_updates import api as plugin_updates_api
from baselith.core.plugins import api as plugins_api
from baselith.core.plugins.exporters import router as backstage
from baselith.plugins.api_routers.routes import index as index_routes
from baselith.plugins.api_routers.routes import status as status_routes

_GUARD = "baselith.core.middleware.platform_guard"


def _status_router() -> APIRouter:
    """``/status`` alone: the module's probes are public by design."""
    router = APIRouter()
    router.routes.extend(r for r in status_routes.router.routes if r.path == "/status")
    return router


#: Updates first, as in ``baselith/core/api/factory.py``: ``/api/plugins/updates``
#: would otherwise be read as ``/api/plugins/{plugin_name}``.
GROUPS: dict[str, APIRouter] = {
    "plugin updates": plugin_updates_api.router,
    "plugin management": plugins_api.router,
    "the Backstage export": backstage.router,
    "indexing": index_routes.router,
    "the deployment status": _status_router(),
}


def _routes() -> list[tuple[str, str, str]]:
    """``(group, method, path)`` for every API route of every group."""
    found = []
    for group, router in GROUPS.items():
        for route in router.routes:
            assert isinstance(route, APIRoute)
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                found.append((group, method, route.path))
    return found


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


def _client(tenant: str) -> TestClient:
    """An app mounting every group, with both role gates bound to ``tenant``."""
    app = FastAPI()
    for router in GROUPS.values():
        app.include_router(router)

    async def gate(request: Request) -> str:
        request.state.user = AuthUser(
            user_id="admin-1", tenant_id=tenant, roles={AuthRole.ADMIN}
        )
        return "admin"

    app.dependency_overrides[require_admin] = gate
    app.dependency_overrides[require_admin_or_job] = gate
    return TestClient(app, raise_server_exceptions=False)


def _call(client: TestClient, method: str, path: str) -> Any:
    return client.request(method, _concrete(path), json={})


def test_the_matrix_covers_the_routes_the_task_names() -> None:
    paths = {(m, p) for _, m, p in _routes()}
    for expected in [
        ("POST", "/api/plugins/{plugin_name}/enable"),
        ("POST", "/api/plugins/{plugin_name}/disable"),
        ("POST", "/api/plugins/{plugin_name}/reload"),
        ("POST", "/api/plugins/reload-all"),
        ("DELETE", "/api/plugins/metrics/system/reset"),
        ("POST", "/api/backstage/publish"),
        ("POST", "/reindex"),
        ("POST", "/index/bootstrap"),
        ("GET", "/index/status"),
        ("GET", "/status"),
    ]:
        assert expected in paths


@pytest.mark.parametrize(("group", "method", "path"), _routes())
def test_a_tenant_bound_admin_is_refused(group: str, method: str, path: str) -> None:
    response = _call(_client("acme"), method, path)
    assert response.status_code == 403, (method, path)
    detail = response.json()["detail"]
    assert detail.startswith(f"{group} spans every tenant")
    assert "acme" not in detail


def _platform_gates() -> list[tuple[str, str, Any]]:
    """``(path, group, dependency)`` of each route's platform dependency."""
    found = []
    for group, router in GROUPS.items():
        for route in router.routes:
            assert isinstance(route, APIRoute)
            (gate,) = [
                d.call
                for d in route.dependant.dependencies
                if getattr(d.call, "__module__", "") == _GUARD
            ]
            found.append((route.path, group, gate))
    return found


def _request_of(tenant: str) -> Any:
    """What the framework's own gate leaves on the request: the principal."""
    user = AuthUser(user_id="admin-1", tenant_id=tenant, roles={AuthRole.ADMIN})
    return SimpleNamespace(
        state=SimpleNamespace(user=user),
        app=SimpleNamespace(dependency_overrides={}),
        client=SimpleNamespace(host="203.0.113.7"),
        url=SimpleNamespace(path="/x"),
        headers={},
    )


@pytest.mark.parametrize(("path", "group", "gate"), _platform_gates())
async def test_a_platform_admin_gets_past_the_gate(
    path: str, group: str, gate: Any
) -> None:
    """The gate alone: running each handler would reach its real backends."""
    assert await gate(_request_of("default"), "admin") == "admin"


@pytest.mark.parametrize(("path", "group", "gate"), _platform_gates())
async def test_a_dedicated_platform_tenant_moves_the_line(
    path: str, group: str, gate: Any
) -> None:
    from baselith.core.config import override_config
    from baselith.core.config.platform_tenant import PlatformConfig

    with override_config(PlatformConfig(platform_tenant_id="platform")):
        assert await gate(_request_of("platform"), "admin") == "admin"
        with pytest.raises(HTTPException) as refused:
            await gate(_request_of("default"), "admin")
    assert refused.value.status_code == 403


def test_no_route_of_a_group_is_left_on_the_role_gate_alone() -> None:
    """Structural: each route's dependencies include a platform dependency."""
    for group, router in GROUPS.items():
        for route in router.routes:
            assert isinstance(route, APIRoute)
            calls = [d.call for d in route.dependant.dependencies]
            assert any(getattr(c, "__module__", "") == _GUARD for c in calls), (
                group,
                route.path,
            )
            assert require_admin not in calls
            assert require_admin_or_job not in calls
