"""Every authenticated HTTP request runs under the principal of its caller.

``enforce_auth`` and a plugin's own guard bind it, but a route that authenticates
some other way (a plugin's own bridge, a dependency that only reads the user) is
still inside ``TenantMiddleware``, which already binds the tenant and the user from
the verified identity. The principal is bound there too, and released with them, so
the RBAC cap does not depend on which guard a route happens to use.
"""

from __future__ import annotations

import pytest

from baselith.core.auth import (
    AgentPrincipal,
    AuthRole,
    AuthUser,
    bind_principal,
    current_principal,
    reset_principal,
)
from baselith.core.middleware.tenant import TenantMiddleware

pytestmark = [pytest.mark.unit]


async def _drive(scope) -> AgentPrincipal | None:
    seen: dict[str, AgentPrincipal | None] = {}

    async def app(scope, receive, send):
        seen["principal"] = current_principal()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive():
        return {"type": "http.request"}

    async def send(_message):
        return None

    await TenantMiddleware(app=app)(scope, receive, send)  # type: ignore[arg-type]
    return seen["principal"]


def _delegated() -> AuthUser:
    return AuthUser(
        user_id="alice",
        tenant_id="acme",
        roles={AuthRole.USER},
        scopes={"reports:read"},
        metadata={"act": {"sub": "agent-7", "client_id": "agent-7"}},
    )


async def test_a_delegated_request_runs_under_its_principal_and_releases_it():
    principal = await _drive({"type": "http", "user": _delegated()})

    assert principal is not None
    assert principal.client_id == "agent-7"
    assert principal.scopes == frozenset({"reports:read"})
    assert current_principal() is None


async def test_a_session_runs_under_a_principal_that_is_not_a_delegation():
    session = AuthUser(user_id="alice", tenant_id="acme", roles={AuthRole.USER})

    principal = await _drive({"type": "http", "user": session})

    assert principal is not None and principal.delegated is False


async def test_an_anonymous_request_binds_none():
    assert await _drive({"type": "http"}) is None


async def test_what_the_request_bound_before_is_restored_after():
    before = AgentPrincipal(user_id="earlier")
    token = bind_principal(before)
    try:
        await _drive({"type": "http", "user": _delegated()})
        assert current_principal() is before
    finally:
        reset_principal(token)
