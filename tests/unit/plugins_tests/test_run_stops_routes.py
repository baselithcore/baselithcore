"""``/run-stops`` — who may stop what, and what each answer claims.

The stops themselves are tested in ``tests/unit/core/orchestration``; here they are
real, on a bridge whose Redis is a dictionary and whose other processes are counted.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from baselith.core.api.errors import install_error_handlers
from baselith.core.auth.types import AuthRole, AuthUser
from baselith.core.middleware import require_admin
from baselith.core.orchestration import run_stops
from baselith.core.orchestration.run_control import reset_run_control
from baselith.plugins.api_routers.routes import run_stops as routes
from tests.unit.core.orchestration.test_run_stops import _Bridge, _Redis

pytestmark = [pytest.mark.unit]

PLATFORM, ACME = "default", "acme"


@pytest.fixture(autouse=True)
def bridge(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Bridge]:
    reset_run_control()
    bridge = _Bridge(_Redis())
    monkeypatch.setattr(run_stops, "_CONFIRM_DELAYS", (0.0,))
    monkeypatch.setattr(
        "baselith.core.orchestration.run_events_bridge._active_bridge", bridge
    )
    monkeypatch.setattr(
        "baselith.core.orchestration.checkpoint_factory.get_default_checkpoint_store",
        lambda: None,
    )
    yield bridge
    reset_run_control()


def _app(tenant: str | None) -> FastAPI:
    """The routes, for an administrator of ``tenant``; ``None`` for no identity."""

    async def admin(request: Request) -> str:
        if tenant is not None:
            request.state.user = AuthUser(
                user_id=f"{tenant}-admin", roles={AuthRole.ADMIN}, tenant_id=tenant
            )
        return "admin"

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(routes.router)
    app.dependency_overrides[require_admin] = admin
    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def call() -> Callable[..., Awaitable[Any]]:
    async def send(tenant: str | None, method: str, path: str = "", **body: Any) -> Any:
        async with _client(_app(tenant)) as client:
            return await client.request(
                method, f"/run-stops{path}", json=body if method == "POST" else None
            )

    return send


async def test_without_credentials_nothing_is_stopped(bridge: _Bridge) -> None:
    app = _app(None)
    app.dependency_overrides.clear()
    async with _client(app) as client:
        for method, path in (("POST", ""), ("GET", ""), ("DELETE", "/global")):
            answer = await client.request(
                method, f"/run-stops{path}", json={"scope": "global"}
            )
            assert answer.status_code in (401, 403), (method, answer.text)
    assert bridge.stops.all() == []


async def test_a_caller_the_gate_cannot_name_is_refused(
    call: Any, bridge: _Bridge
) -> None:
    assert (await call(None, "POST", scope="global")).status_code == 403
    assert bridge.stops.all() == []


@pytest.mark.parametrize(
    "body",
    [
        {"scope": "global"},
        {"scope": "tenant", "tenant_id": "globex"},
        {"scope": "agent", "agent": "courier", "tenant_id": "globex"},
    ],
)
async def test_a_tenants_administrator_reaches_no_further_than_the_tenant(
    call: Any, bridge: _Bridge, body: dict[str, str]
) -> None:
    assert (await call(ACME, "POST", **body)).status_code == 403
    assert bridge.stops.all() == []


@pytest.mark.parametrize(
    ("tenant", "body", "scope"),
    [
        (ACME, {"scope": "tenant"}, (ACME, None)),
        # Never everybody's, though the body names no tenant.
        (ACME, {"scope": "agent", "agent": "courier"}, (ACME, "courier")),
        (PLATFORM, {"scope": "global"}, (None, None)),
        (PLATFORM, {"scope": "tenant", "tenant_id": ACME}, (ACME, None)),
        (PLATFORM, {"scope": "agent", "agent": "courier"}, (None, "courier")),
    ],
)
async def test_the_scope_that_is_stopped(
    call: Any, tenant: str, body: dict[str, str], scope: tuple[str | None, str | None]
) -> None:
    answer = await call(tenant, "POST", reason="drill", **body)
    assert answer.status_code == 200, answer.text
    stop = answer.json()
    assert (stop["tenant_id"], stop["agent"]) == scope
    assert stop["created_by"] == f"{tenant}-admin" and stop["reason"] == "drill"
    assert stop["confirmed_processes"] == 1


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"scope": "agent"},
        {"scope": "global", "tenant_id": ACME},
        {"scope": "tenant", "agent": "courier"},
    ],
)
async def test_a_scope_in_doubt_stops_nothing(
    call: Any, bridge: _Bridge, body: dict[str, str]
) -> None:
    assert (await call(PLATFORM, "POST", **body)).status_code == 422
    assert bridge.stops.all() == []


async def test_reading_and_lifting_follow_the_same_limit(call: Any) -> None:
    wide = (await call(PLATFORM, "POST", scope="global")).json()["stop_id"]
    own = (await call(ACME, "POST", scope="tenant")).json()["stop_id"]

    async def listed(tenant: str) -> set[str]:
        stops = (await call(tenant, "GET")).json()["stops"]
        return {stop["stop_id"] for stop in stops}

    assert await listed(PLATFORM) == {wide, own}
    assert await listed(ACME) == {own}
    assert (await call(ACME, "DELETE", f"/{wide}")).status_code == 404
    assert (await call("globex", "DELETE", f"/{own}")).status_code == 404
    assert await listed(PLATFORM) == {wide, own}

    assert (await call(ACME, "DELETE", f"/{own}")).status_code == 200
    assert (await call(PLATFORM, "DELETE", f"/{wide}")).status_code == 200
    assert await listed(PLATFORM) == set()
    assert (await call(PLATFORM, "DELETE", f"/{wide}")).status_code == 404


@pytest.mark.parametrize(
    "scope",
    [{"scope": "tenant"}, {"scope": "agent", "agent": "courier"}],
    ids=["tenant", "agent"],
)
async def test_a_tenant_cannot_loosen_what_the_platform_set(
    call: Any, bridge: _Bridge, scope: dict[str, str]
) -> None:
    agents = {"courier"}
    above = await call(PLATFORM, "POST", tenant_id=ACME, reason="fraud", **scope)
    assert above.json()["set_by_platform"] is True
    above_id = above.json()["stop_id"]

    # Seen, so that they know why their runs end; not why or by whom.
    [seen] = (await call(ACME, "GET")).json()["stops"]
    assert (seen["stop_id"], seen["set_by_platform"]) == (above_id, True)
    assert seen["reason"] is None and seen["created_by"] is None
    assert (await call(ACME, "DELETE", f"/{above_id}")).status_code == 403

    # Their own stop of the same scope stands beside it.
    own = await call(ACME, "POST", reason="ours", **scope)
    assert own.status_code == 200 and own.json()["set_by_platform"] is False
    own_id = own.json()["stop_id"]
    assert own_id != above_id
    kept = {
        stop["stop_id"]: stop for stop in (await call(PLATFORM, "GET")).json()["stops"]
    }
    assert kept[above_id]["reason"] == "fraud"
    assert kept[above_id]["created_by"] == f"{PLATFORM}-admin"
    assert kept[own_id]["reason"] == "ours"

    # Lifting one leaves the other in force.
    assert (await call(ACME, "DELETE", f"/{own_id}")).status_code == 200
    assert bridge.stops.match(ACME, agents)
    assert (await call(PLATFORM, "DELETE", f"/{above_id}")).status_code == 200
    assert bridge.stops.match(ACME, agents) is None

    # The platform may lift the tenant's as well.
    await call(ACME, "POST", **scope)
    assert (await call(PLATFORM, "DELETE", f"/{own_id}")).status_code == 200
    assert bridge.stops.all() == []


async def test_a_stop_that_does_not_say_who_set_it_is_the_platforms(
    call: Any, bridge: _Bridge
) -> None:
    """Written by a version that did not record it, in the same Redis."""
    stop_id = run_stops.RunStop(tenant_id=ACME).stop_id
    old = {"tenant_id": ACME, "agent": None, "reason": "r", "created_by": "acme-admin"}
    await bridge.stops._client.hset(
        run_stops.STOPS_KEY,
        mapping={stop_id: json.dumps({**old, "created_at": 1.0}), "revision": "1"},
    )
    [seen] = (await call(ACME, "GET")).json()["stops"]
    assert seen["set_by_platform"] is True and seen["created_by"] is None
    assert (await call(ACME, "DELETE", f"/{stop_id}")).status_code == 403
    await call(ACME, "POST", scope="tenant")
    assert len(bridge.stops.all()) == 2
    assert (await call(PLATFORM, "DELETE", f"/{stop_id}")).status_code == 200


async def test_a_stop_not_everybody_confirmed_is_no_success(
    call: Any, bridge: _Bridge
) -> None:
    bridge.others = 1
    answer = await call(PLATFORM, "POST", scope="global")
    assert answer.status_code == 409
    assert answer.json()["code"] == "stop_not_confirmed"
    assert "1 of 2 processes" in answer.text
    assert len(bridge.stops.all()) == 1  # in force all the same, as the text says


async def test_without_the_bridge_every_route_says_so(
    call: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "baselith.core.orchestration.run_events_bridge._active_bridge", None
    )
    for method, path in (("POST", ""), ("GET", ""), ("DELETE", "/global")):
        answer = await call(PLATFORM, method, path, scope="global")
        assert answer.status_code == 409
        assert answer.json()["code"] == "stop_channel_off"


async def test_an_unreachable_redis_is_503(call: Any, bridge: _Bridge) -> None:
    bridge.stops._client.down = True
    for method, path in (("POST", ""), ("GET", ""), ("DELETE", "/global")):
        answer = await call(PLATFORM, method, path, scope="global")
        assert answer.status_code == 503
        assert answer.json()["code"] == "stop_store_unavailable"
