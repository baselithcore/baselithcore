"""Tests for the /compliance AI-governance API."""

from __future__ import annotations

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from baselith.core.api.errors import install_error_handlers
from baselith.core.auth.types import AuthRole, AuthUser
from baselith.core.compliance.documents import reset_document_services
from baselith.core.compliance.post_market import (
    MonitoringMetric,
    PostMarketMonitoringPlan,
)
from baselith.core.compliance.post_market_service import (
    get_post_market_service,
    reset_post_market_service,
)
from baselith.core.compliance.registry import (
    get_ai_system_registry,
    reset_ai_system_registry,
)
from baselith.core.middleware import require_user
from baselith.plugins.api_routers.compliance import router


@pytest.fixture(autouse=True)
def _clean_state():
    reset_ai_system_registry()
    reset_document_services()
    reset_post_market_service()
    yield
    reset_ai_system_registry()
    reset_document_services()
    reset_post_market_service()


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
            ("GET", "/compliance/post-market"),
            ("GET", "/compliance/profile"),
            ("GET", "/compliance/audit/verify"),
            ("GET", "/compliance/risk-management"),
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


class TestDocuments:
    def test_draft_documentation_from_a_registered_system(self, client):
        created = client.post(
            "/compliance/systems", json={"name": "s", "intended_purpose": "rank"}
        ).json()
        resp = client.post(
            "/compliance/documentation/draft",
            params={"system_id": created["system"]["id"]},
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["is_complete"] is False
        assert "development_process" in body["missing_sections"]

    def test_draft_for_unknown_system_is_a_404(self, client):
        resp = client.post(
            "/compliance/documentation/draft", params={"system_id": "nope"}
        )
        assert resp.status_code == 404

    def test_documentation_listing_can_filter_incomplete(self, client):
        created = client.post("/compliance/systems", json={"name": "s"}).json()
        client.post(
            "/compliance/documentation/draft",
            params={"system_id": created["system"]["id"]},
        )
        assert client.get("/compliance/documentation").json()["count"] == 1
        assert (
            client.get(
                "/compliance/documentation", params={"incomplete_only": True}
            ).json()["count"]
            == 1
        )

    def test_fria_and_ropa_listings_are_empty_by_default(self, client):
        assert client.get("/compliance/fria").json()["count"] == 0
        assert client.get("/compliance/ropa").json()["count"] == 0


class TestPostMarket:
    def _plan(self) -> PostMarketMonitoringPlan:
        return PostMarketMonitoringPlan(
            system_id="sys-1",
            objectives="drift",
            metrics=[MonitoringMetric(name="accuracy", threshold=0.9)],
            data_sources=["logs"],
            corrective_action_process="freeze",
            responsible_contacts=["ml-ops@example.test"],
        )

    def test_observe_flags_a_breach(self, client):
        plan = self._plan()
        anyio.run(lambda: get_post_market_service().save(plan))
        resp = client.post(
            f"/compliance/post-market/{plan.id}/observe",
            json={"metric": "accuracy", "value": 0.5},
        )
        assert resp.status_code == 200
        assert resp.json()["is_breach"] is True

    def test_undeclared_metric_is_a_400(self, client):
        plan = self._plan()
        anyio.run(lambda: get_post_market_service().save(plan))
        resp = client.post(
            f"/compliance/post-market/{plan.id}/observe",
            json={"metric": "nope", "value": 1.0},
        )
        assert resp.status_code == 400

    def test_unknown_plan_is_a_404(self, client):
        resp = client.post(
            "/compliance/post-market/nope/observe",
            json={"metric": "accuracy", "value": 1.0},
        )
        assert resp.status_code == 404

    def test_review_resets_the_cadence(self, client):
        plan = self._plan()
        anyio.run(lambda: get_post_market_service().save(plan))
        resp = client.post(f"/compliance/post-market/{plan.id}/review")
        assert resp.json()["last_reviewed_at"] is not None

    def test_listing_flags_overdue_reviews(self, client):
        from datetime import UTC, datetime, timedelta

        plan = self._plan()
        plan.created_at = datetime.now(UTC) - timedelta(days=400)
        anyio.run(lambda: get_post_market_service().save(plan))
        body = client.get("/compliance/post-market").json()
        assert body["plans"][0]["review_overdue"] is True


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


#: Route groups (the first segment after ``/compliance``) the governance
#: artefacts own: they leave core, so each operation is announced as deprecated.
LEAVING_GROUPS = frozenset(
    {
        "documentation",
        "fria",
        "ropa",
        "post-market",
        "risk-management",
        "instructions",
        "dpia",
    }
)

#: What core keeps: the inventory, the deployment posture, the audit check and
#: the Art. 22 routes, which serve ``baselith.core.privacy.automated_decisions``.
KEPT_GROUPS = frozenset(
    {
        "systems",
        "summary",
        "pending-registration",
        "automated-decisions",
        "profile",
        "audit",
    }
)


class TestLeavingRoutesAreDeprecated:
    """Release A announces the removal in the OpenAPI document; nothing is removed."""

    @staticmethod
    def _operations() -> dict[tuple[str, str], dict]:
        schema = _client().app.openapi()
        return {
            (method.upper(), path): operation
            for path, item in schema["paths"].items()
            for method, operation in item.items()
        }

    @staticmethod
    def _group(path: str) -> str:
        return path.removeprefix("/compliance/").split("/")[0]

    def test_leaving_routes_are_deprecated_in_openapi(self):
        operations = self._operations()

        leaving = {
            key: op
            for key, op in operations.items()
            if self._group(key[1]) in LEAVING_GROUPS
        }
        assert len(leaving) == 17
        assert {self._group(path) for _, path in leaving} == LEAVING_GROUPS
        for (method, path), operation in leaving.items():
            assert operation.get("deprecated") is True, f"{method} {path}"

    def test_kept_routes_are_not_deprecated(self):
        operations = self._operations()

        kept = {
            key: op
            for key, op in operations.items()
            if self._group(key[1]) in KEPT_GROUPS
        }
        assert len(kept) == 11
        assert {self._group(path) for _, path in kept} == KEPT_GROUPS
        for (method, path), operation in kept.items():
            assert not operation.get("deprecated"), f"{method} {path}"

    def test_every_route_is_one_or_the_other(self):
        groups = {self._group(path) for _, path in self._operations()}

        assert groups == LEAVING_GROUPS | KEPT_GROUPS

    def test_a_deprecated_route_still_answers(self, client):
        assert client.get("/compliance/fria").status_code == 200
        assert client.get("/compliance/documentation").status_code == 200
