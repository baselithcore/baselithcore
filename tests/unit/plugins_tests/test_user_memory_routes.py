"""``/memories`` for the person, ``/admin/tenants/{id}/user-memory`` for the admin."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

import baselith.plugins.api_routers.routes.user_memories as routes
from baselith.core.api.errors import install_error_handlers
from baselith.core.auth.types import AuthRole, AuthUser
from baselith.core.config.memory import UserMemoryConfig
from baselith.core.config.overrides import override_config
from baselith.core.middleware import require_user
from baselith.core.privacy.holds import register_hold_source, unregister_hold_source
from baselith.core.services.user_memory import service as service_module
from baselith.core.services.user_memory.service import UserMemoryService
from baselith.core.services.user_memory.store import InMemoryUserMemoryStore
from baselith.plugins.api_routers.routes.admin import verify_credentials
from tests.unit.core.services.user_memory.store_contract import memory, tenant

pytestmark = [pytest.mark.unit]

SWITCH = "/admin/tenants/acme/user-memory"


@pytest.fixture
def config():
    made = UserMemoryConfig(USER_MEMORY_ENABLED=True, USER_MEMORY_BACKEND="memory")
    with override_config(made):
        yield made


@pytest.fixture
async def service(config, monkeypatch) -> UserMemoryService:
    made = UserMemoryService(store=InMemoryUserMemoryStore())
    monkeypatch.setattr(service_module, "_service", made)
    with tenant("acme"):
        await made.set_tenant_enabled(True, by="admin")
    return made


@pytest.fixture
def audit(monkeypatch) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []

    class _Recorder:
        async def log(self, event_type: Any, **kwargs: Any) -> None:
            records.append({"type": event_type.value, **kwargs})

    monkeypatch.setattr(routes, "get_audit_logger", lambda: _Recorder())
    return records


def _client(user_id: str = "ann", *, admin: bool = False, **user: Any) -> AsyncClient:
    from baselith.core.context import set_tenant_context
    from baselith.core.middleware._identity_binding import bind_user_identity

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(routes.router)
    app.include_router(routes.admin_router)

    async def signed_in(request: Request) -> str:
        set_tenant_context("acme")
        identity = AuthUser(user_id, "acme", **{"roles": {AuthRole.USER}, **user})
        bind_user_identity(identity)
        request.state.user = identity
        return next(iter(identity.roles)).value

    app.dependency_overrides[require_user] = signed_in
    if admin:
        app.dependency_overrides[verify_credentials] = lambda: "root"
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _seed(service: UserMemoryService, user: str, *facts: Any) -> None:
    with tenant("acme"):
        await service.store.save(user, facts)


async def test_a_person_sees_only_their_own(service) -> None:
    mine = memory("mine")
    await _seed(service, "ann", mine)
    await _seed(service, "bob", memory("his"))
    async with _client() as client:
        body = (await client.get("/memories")).json()
    assert (body["active"], body["paused"], body["retention_days"]) == (
        True,
        False,
        180,
    )
    (seen,) = body["memories"]
    assert (seen["id"], seen["content"], seen["topic"]) == (mine.id, "mine", "work")
    assert seen["conversation_id"] == "conv"
    said, expires = (
        datetime.fromisoformat(seen[k]) for k in ("updated_at", "expires_at")
    )
    assert said.timestamp() == pytest.approx(mine.updated_at, abs=1e-3)
    assert (expires - said).days == 180


async def test_pausing_stops_use_and_keeps_the_list(service) -> None:
    await _seed(service, "ann", memory("mine"))
    async with _client() as client:
        paused = await client.put("/memories/settings", json={"paused": True})
        assert paused.json() == {
            "paused": True,
            "restricted": False,
            "active": False,
        }
        body = (await client.get("/memories")).json()
        assert (body["active"], len(body["memories"])) == (False, 1)
        resumed = await client.put("/memories/settings", json={"paused": False})
        assert resumed.json()["active"] is True
        assert (await client.put("/memories/settings", json={})).status_code == 422


async def test_deleting_one_and_somebody_elses(service) -> None:
    mine, his = memory("mine"), memory("his")
    await _seed(service, "ann", mine)
    await _seed(service, "bob", his)
    async with _client() as client:
        assert (await client.delete(f"/memories/{mine.id}")).status_code == 204
        again = await client.delete(f"/memories/{mine.id}")
        other = await client.delete(f"/memories/{his.id}")
    assert again.status_code == other.status_code == 404
    assert again.json()["detail"] == other.json()["detail"]
    with tenant("acme"):
        assert len(await service.list_for("bob")) == 1


async def test_deleting_everything_is_audited_without_the_text(service, audit) -> None:
    await _seed(service, "ann", memory("private thing"), memory("b"))
    async with _client() as client:
        assert (await client.delete("/memories")).json() == {"deleted": 2}
    (row,) = audit
    assert row["type"] == "privacy.erase" or "erase" in row["type"]
    assert (row["resource"], row["details"]) == ("ann", {"removed": 2})
    assert "private thing" not in str(audit)


async def test_a_hold_answers_409(service) -> None:
    from baselith.core.privacy.holds import DestructionHold

    mine = memory("mine")
    await _seed(service, "ann", mine)

    async def source(query):
        return (DestructionHold("h", "acme", "ann", "test"),)

    register_hold_source("test", source)
    try:
        async with _client() as client:
            for path in ("/memories", f"/memories/{mine.id}"):
                refused = await client.delete(path)
                assert refused.status_code == 409 and "on hold" in refused.text
            paused = await client.put("/memories/settings", json={"paused": True})
            assert paused.status_code == 200
    finally:
        unregister_hold_source("test")


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/memories"),
        ("DELETE", "/memories"),
        ("DELETE", "/memories/x"),
        ("PUT", "/memories/settings"),
    ],
)
async def test_an_api_key_and_a_narrow_token_are_refused(service, method, path) -> None:
    body = {"paused": True} if method == "PUT" else None
    async with _client("ann", metadata={"auth_method": "api_key"}) as client:
        key = await client.request(method, path, json=body)
    assert key.status_code == 403 and "signed-in person" in key.text
    held = "memory:read" if method != "GET" else "memory:write"
    narrow = {"roles": {AuthRole.SCOPED}, "scopes": {held}}
    async with _client("ann", **narrow) as client:
        refused = await client.request(method, path, json=body)
    assert refused.status_code == 403
    assert refused.json()["code"] == "insufficient_scope"


async def test_a_restriction_is_shown_and_resuming_does_not_lift_it(service) -> None:
    with tenant("acme"):
        await service.store.set_restricted("ann", True)
    async with _client() as client:
        body = (await client.get("/memories")).json()
        resumed = await client.put("/memories/settings", json={"paused": False})
    assert (body["restricted"], body["paused"], body["active"]) == (True, False, False)
    assert resumed.json() == {"paused": False, "restricted": True, "active": False}


async def test_the_admin_switches_one_tenant(service, audit) -> None:
    async with _client(admin=True) as client:
        assert (await client.get(SWITCH)).json() == {"enabled": True}
        off = await client.put(SWITCH, json={"enabled": False})
        assert off.json() == {"enabled": False}
        assert (await client.get(SWITCH)).json() == {"enabled": False}
        other = "/admin/tenants/other/user-memory"
        assert (await client.put(other, json={"enabled": True})).status_code == 200
        assert (await client.get(SWITCH)).json() == {"enabled": False}
        reserved = await client.put(
            "/admin/tenants/system/user-memory", json={"enabled": True}
        )
        assert reserved.status_code == 400
    assert [(r["resource"], r["action"]) for r in audit] == [
        ("tenant:acme", "user_memory_disabled"),
        ("tenant:other", "user_memory_enabled"),
    ]
    assert audit[0]["details"] == {"by": "root"}


async def test_looking_at_a_tenant_does_not_stay_in_it(service, audit) -> None:
    from baselith.core.context import get_current_tenant_id

    with tenant("mine"):
        await routes.tenant_switch("other", "root")
        assert get_current_tenant_id() == "mine"
        switch = routes.TenantMemorySwitch(enabled=True)
        await routes.set_tenant_switch("other", switch, "root")
        assert get_current_tenant_id() == "mine"


async def test_the_switch_needs_the_admins_credentials(service) -> None:
    async with _client() as client:
        assert (await client.get(SWITCH)).status_code == 401
        assert (await client.put(SWITCH, json={"enabled": True})).status_code == 401


def test_the_routes_exist_only_with_the_feature(config) -> None:
    from baselith.plugins.api_routers.plugin import ApiRoutersPlugin

    def paths() -> set[str]:
        app = FastAPI()
        for router in ApiRoutersPlugin().get_routers():
            app.include_router(router)
        return set(app.openapi()["paths"])

    mounted = {p for p in paths() if "memor" in p}
    assert {p.removeprefix("/v1") for p in mounted} >= {
        "/memories",
        "/memories/settings",
        "/memories/{memory_id}",
        "/admin/tenants/{tenant_id}/user-memory",
    }
    with override_config(UserMemoryConfig(USER_MEMORY_ENABLED=False)):
        assert not {p for p in paths() if "/memories" in p or "user-memory" in p}
