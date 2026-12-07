"""Tests for the /compliance AI-governance API."""

from __future__ import annotations

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Match

from baselith.core.api.errors import install_error_handlers
from baselith.core.auth.types import AuthRole, AuthUser
from baselith.core.compliance.registry import (
    get_ai_system_registry,
    reset_ai_system_registry,
)
from baselith.core.middleware import require_user
from baselith.plugins.api_routers.compliance import router


@pytest.fixture(autouse=True)
def _clean_state():
    reset_ai_system_registry()
    yield
    reset_ai_system_registry()


def _client(scopes: set[str] | None = None, tenant_id: str = "default") -> TestClient:
    user = AuthUser(
        user_id="dpo",
        tenant_id=tenant_id,
        roles={AuthRole.USER},
        scopes=scopes if scopes is not None else {"compliance:manage"},
    )
    app = FastAPI()
    # The scope choke point raises InsufficientScopeError; the real app maps it
    # to a 403 problem document, so the test app must install the same handlers.
    install_error_handlers(app)
    app.include_router(router)

    @app.middleware("http")
    async def _attach_user(request, call_next):
        request.state.user = user
        return await call_next(request)

    app.dependency_overrides[require_user] = lambda: user
    return TestClient(app)


@pytest.fixture
def client():
    return _client()


class TestAuthorization:
    def test_missing_scope_is_rejected(self):
        resp = _client(scopes=set()).get("/compliance/systems")
        assert resp.status_code == 403

    def test_scope_grants_access(self, client):
        assert client.get("/compliance/systems").status_code == 200


class TestPlatformOnly:
    """The registers have no tenant column: one set of records per deployment."""

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/compliance/systems"),
            ("POST", "/compliance/systems/x/reclassify"),
            ("GET", "/compliance/profile"),
            ("GET", "/compliance/audit/verify"),
            ("GET", "/compliance/automated-decisions"),
        ],
    )
    def test_a_credential_of_another_tenant_is_refused(self, method, path):
        resp = _client(tenant_id="acme").request(method, path)

        assert resp.status_code == 403
        assert "platform-level credentials" in resp.text

    def test_the_platform_credential_still_reads(self):
        assert _client().get("/compliance/systems").status_code == 200


class TestRegistry:
    def test_reclassifying_keeps_a_prohibited_system_prohibited(self, client):
        created = client.post(
            "/compliance/systems",
            json={"name": "scorer", "prohibited_practices": ["social_scoring"]},
        ).json()
        system_id = created["system"]["id"]
        assert created["system"]["risk_category"] == "prohibited"

        body = client.post(f"/compliance/systems/{system_id}/reclassify").json()

        assert body["system"]["risk_category"] == "prohibited"
        assert body["system"]["prohibited_practices"] == ["social_scoring"]

    def test_register_derives_the_risk_category(self, client):
        resp = client.post(
            "/compliance/systems",
            json={
                "name": "cv-screener",
                "annex_iii_areas": ["employment_and_worker_management"],
            },
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["system"]["risk_category"] == "high_risk"
        assert "Annex III" in " ".join(body["classification"]["citations"])

    def test_unknown_enum_value_is_a_400(self, client):
        resp = client.post(
            "/compliance/systems", json={"name": "x", "annex_iii_areas": ["nonsense"]}
        )
        assert resp.status_code == 400

    def test_prohibited_practice_is_recorded_not_rejected(self, client):
        resp = client.post(
            "/compliance/systems",
            json={"name": "scorer", "prohibited_practices": ["social_scoring"]},
        )
        assert resp.status_code == 201
        assert resp.json()["system"]["risk_category"] == "prohibited"

    def test_blocking_mode_refuses_a_prohibited_practice(self, client, monkeypatch):
        from baselith.core.config import compliance as compliance_config

        monkeypatch.setenv("COMPLIANCE_BLOCK_PROHIBITED_PRACTICES", "true")
        compliance_config._compliance_config = None
        try:
            resp = client.post(
                "/compliance/systems",
                json={"name": "scorer", "prohibited_practices": ["social_scoring"]},
            )
            assert resp.status_code == 422
            assert "Art. 5(1)(c)" in resp.json()["detail"]
        finally:
            compliance_config._compliance_config = None

    def test_get_system_returns_its_obligations(self, client):
        created = client.post(
            "/compliance/systems",
            json={"name": "s", "annex_iii_areas": ["law_enforcement"]},
        ).json()
        resp = client.get(f"/compliance/systems/{created['system']['id']}")
        assert resp.status_code == 200
        assert any("Art. 11" in o for o in resp.json()["obligations"])

    def test_unknown_system_is_a_404(self, client):
        assert client.get("/compliance/systems/nope").status_code == 404

    def test_lifecycle_transition_stamps_the_date(self, client):
        created = client.post("/compliance/systems", json={"name": "s"}).json()
        resp = client.post(
            f"/compliance/systems/{created['system']['id']}/lifecycle",
            json={"stage": "placed_on_market"},
        )
        assert resp.status_code == 200
        assert resp.json()["placed_on_market_at"] is not None

    def test_invalid_lifecycle_stage_is_a_400(self, client):
        created = client.post("/compliance/systems", json={"name": "s"}).json()
        resp = client.post(
            f"/compliance/systems/{created['system']['id']}/lifecycle",
            json={"stage": "teleported"},
        )
        assert resp.status_code == 400

    def test_reclassify_reflects_changed_facts(self, client):
        created = client.post("/compliance/systems", json={"name": "s"}).json()
        system_id = created["system"]["id"]
        # Mutate the stored record the way an operator would, then re-derive.
        anyio.run(
            lambda: _add_annex_iii(
                system_id, "administration_of_justice_and_democratic_processes"
            )
        )
        resp = client.post(f"/compliance/systems/{system_id}/reclassify")
        assert resp.json()["system"]["risk_category"] == "high_risk"

    def test_summary_and_pending_registration(self, client):
        client.post(
            "/compliance/systems",
            json={
                "name": "hr",
                "annex_iii_areas": ["employment_and_worker_management"],
            },
        )
        summary = client.get("/compliance/summary").json()
        assert summary["total"] == 1
        assert summary["by_category"]["high_risk"] == 1
        pending = client.get("/compliance/pending-registration").json()
        assert pending["count"] == 1

    def test_filter_by_risk_category(self, client):
        client.post(
            "/compliance/systems", json={"name": "bot", "interacts_with_humans": True}
        )
        resp = client.get(
            "/compliance/systems", params={"risk_category": "limited_risk"}
        )
        assert resp.json()["count"] == 1
        assert (
            client.get(
                "/compliance/systems", params={"risk_category": "bogus"}
            ).status_code
            == 400
        )


async def _add_annex_iii(system_id: str, area: str) -> None:
    from baselith.core.compliance.types import AnnexIIIArea

    registry = get_ai_system_registry()
    system = await registry.require(system_id)
    system.annex_iii_areas = [AnnexIIIArea(area)]


class TestPosture:
    def test_profile_endpoint_reports_without_enabling(self, client, monkeypatch):
        monkeypatch.setenv("BASELITH_COMPLIANCE_PROFILE", "ai-act-high-risk")
        body = client.get("/compliance/profile").json()
        assert body["profile"] == "ai-act-high-risk"
        assert body["satisfied"] is False
        assert "AUDIT_ENABLED" in body["gaps"]

    def test_audit_verify_reports_when_no_durable_sink(self, client):
        from baselith.core.observability.audit import reset_audit_logger

        reset_audit_logger()
        try:
            body = client.get("/compliance/audit/verify").json()
            assert body["ok"] is None
            assert "AUDIT_DB_PATH" in body["reason"]
        finally:
            reset_audit_logger()

    def test_audit_verify_walks_the_chain_off_the_event_loop(
        self, client, tmp_path, monkeypatch
    ):
        import threading

        from baselith.core.observability import audit_setup
        from baselith.core.observability.audit import AuditEvent, AuditEventType
        from baselith.core.observability.audit_chain import SQLiteAuditSink

        sink = SQLiteAuditSink(tmp_path / "audit.db")
        anyio.run(sink.write, AuditEvent(AuditEventType.CUSTOM, action="a"))
        threads: list[str] = []
        verify = sink.verify_chain

        def _recording():
            threads.append(threading.current_thread().name)
            return verify()

        monkeypatch.setattr(sink, "verify_chain", _recording)
        monkeypatch.setattr(audit_setup, "get_durable_audit_sink", lambda: sink)
        loop_thread: list[str] = []

        @client.app.middleware("http")
        async def _note_loop(request, call_next):
            loop_thread.append(threading.current_thread().name)
            return await call_next(request)

        body = client.get("/compliance/audit/verify").json()

        assert body["ok"] is True and body["checked"] == 1
        assert threads and threads[0] != loop_thread[0]
        sink.close()


# The 11 operations the router serves once the governance artefacts left core.
KEPT_OPERATIONS = frozenset(
    {
        ("GET", "/compliance/systems"),
        ("POST", "/compliance/systems"),
        ("GET", "/compliance/systems/{system_id}"),
        ("POST", "/compliance/systems/{system_id}/reclassify"),
        ("POST", "/compliance/systems/{system_id}/lifecycle"),
        ("GET", "/compliance/summary"),
        ("GET", "/compliance/pending-registration"),
        ("GET", "/compliance/profile"),
        ("GET", "/compliance/audit/verify"),
        ("GET", "/compliance/automated-decisions"),
        (
            "GET",
            "/compliance/automated-decisions/{activity_id}/subject-information",
        ),
    }
)

#: One request per removed operation (17), by the path it used to answer on.
REMOVED_REQUESTS = (
    ("GET", "/compliance/documentation"),
    ("POST", "/compliance/documentation/draft?system_id=x"),
    ("GET", "/compliance/fria"),
    ("GET", "/compliance/ropa"),
    ("GET", "/compliance/post-market"),
    ("POST", "/compliance/post-market/p/observe"),
    ("POST", "/compliance/post-market/p/review"),
    ("GET", "/compliance/risk-management"),
    ("GET", "/compliance/risk-management/r"),
    ("POST", "/compliance/risk-management/r/review"),
    ("GET", "/compliance/instructions"),
    ("POST", "/compliance/instructions/draft"),
    ("GET", "/compliance/instructions/i"),
    ("POST", "/compliance/instructions/i/issue"),
    ("GET", "/compliance/dpia"),
    ("POST", "/compliance/dpia/d/complete"),
    ("POST", "/compliance/dpia/d/prior-consultation"),
)


@pytest.fixture
def served_app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """The app the ``api_routers`` plugin mounts under ``COMPLIANCE_ENABLED=true``."""
    from baselith.core.config.compliance import reset_compliance_config
    from baselith.plugins.api_routers.plugin import ApiRoutersPlugin

    monkeypatch.setenv("COMPLIANCE_ENABLED", "true")
    monkeypatch.delenv("API_V1_ENABLED", raising=False)
    reset_compliance_config()
    user = AuthUser(user_id="dpo", roles={AuthRole.USER}, scopes={"compliance:manage"})
    app = FastAPI()
    install_error_handlers(app)
    for router_ in ApiRoutersPlugin().get_routers():
        app.include_router(router_)

    @app.middleware("http")
    async def _attach_user(request, call_next):
        request.state.user = user
        return await call_next(request)

    app.dependency_overrides[require_user] = lambda: user
    yield app
    reset_compliance_config()


class TestServedRoutes:
    def test_prod_router_serves_kept_routes_and_404s_the_rest(self, served_app):
        client = TestClient(served_app)

        # The documented operations answer ...
        assert client.get("/compliance/systems").status_code == 200
        assert client.get("/compliance/summary").status_code == 200
        assert client.get("/compliance/pending-registration").status_code == 200
        assert client.get("/compliance/profile").status_code == 200
        assert client.get("/compliance/audit/verify").status_code == 200
        assert client.get("/compliance/automated-decisions").status_code == 200
        created = client.post("/compliance/systems", json={"name": "s"})
        assert created.status_code == 201
        system_id = created.json()["system"]["id"]
        assert client.get(f"/compliance/systems/{system_id}").status_code == 200
        for action, body in (
            ("reclassify", None),
            ("lifecycle", {"stage": "development"}),
        ):
            reply = client.post(f"/compliance/systems/{system_id}/{action}", json=body)
            assert reply.status_code == 200, action
        # ... and the removed groups are not routes any more, on either prefix.
        for prefix in ("", "/v1"):
            for method, path in REMOVED_REQUESTS:
                resp = client.request(method, prefix + path)
                assert resp.status_code == 404, (prefix, method, path)

    def test_no_route_of_the_app_matches_a_removed_request(self, served_app):
        # A 404 alone cannot tell an unmounted route from a mounted one whose
        # handler answers "not found" for an unknown id, so ask the router.
        assert len(REMOVED_REQUESTS) == 17
        for prefix in ("", "/v1"):
            for method, target in REMOVED_REQUESTS:
                scope = {
                    "type": "http",
                    "method": method,
                    "path": prefix + target.partition("?")[0],
                }
                matching = [
                    route
                    for route in served_app.routes
                    if route.matches(scope)[0] == Match.FULL
                ]
                assert not matching, (prefix, method, target)

    def test_the_openapi_document_lists_exactly_the_kept_operations(self, served_app):
        paths = served_app.openapi()["paths"]

        for prefix in ("", "/v1"):
            served = {
                (method.upper(), path.removeprefix(prefix))
                for path, item in paths.items()
                if path.removeprefix(prefix).startswith("/compliance")
                and path.startswith(prefix + "/compliance")
                for method in item
            }
            assert served == KEPT_OPERATIONS, prefix

    def test_no_compliance_operation_is_deprecated_on_the_v1_surface(self, served_app):
        paths = served_app.openapi()["paths"]

        for path, item in paths.items():
            if not path.startswith("/v1/compliance"):
                continue
            for method, operation in item.items():
                assert not operation.get("deprecated"), f"{method} {path}"
