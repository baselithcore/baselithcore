"""Tests for the GDPR Art. 22 endpoints under ``/compliance``."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from baselith.core.api.errors import install_error_handlers
from baselith.core.auth.types import AuthRole, AuthUser
from baselith.core.middleware import require_user
from baselith.core.privacy.automated_decisions import (
    Art22Ground,
    AutomatedDecisionActivity,
    get_automated_decision_registry,
    reset_automated_decision_registry,
)
from baselith.plugins.api_routers.compliance import router


@pytest.fixture(autouse=True)
def _clean_state():
    reset_automated_decision_registry()
    yield
    reset_automated_decision_registry()


@pytest.fixture
def client():
    user = AuthUser(user_id="dpo", roles={AuthRole.USER}, scopes={"compliance:manage"})
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(router)

    @app.middleware("http")
    async def _attach_user(request, call_next):
        request.state.user = user
        return await call_next(request)

    app.dependency_overrides[require_user] = lambda: user
    return TestClient(app)


class TestAuthPosture:
    def test_unauthenticated_request_is_refused(self):
        """The Art. 22 routes inherit `require_user` from the parent compliance
        router; without an identity (and thus without `compliance:manage`) every
        route must refuse — this pins the fail-closed posture against a future
        middleware that populates `request.state.user` more loosely."""
        app = FastAPI()
        install_error_handlers(app)
        app.include_router(router)
        client = TestClient(app)
        for method, path in [
            ("GET", "/compliance/automated-decisions"),
            ("GET", "/compliance/automated-decisions/x/subject-information"),
        ]:
            resp = client.request(method, path)
            assert resp.status_code in (401, 403), (path, resp.status_code)


class TestAutomatedDecisions:
    def test_non_compliant_filter_surfaces_missing_safeguards(self, client):
        registry = get_automated_decision_registry()
        registry.register(AutomatedDecisionActivity(name="unguarded"))
        body = client.get(
            "/compliance/automated-decisions", params={"non_compliant_only": True}
        ).json()
        assert body["count"] == 1
        assert any("Art. 22(2)" in m for m in body["activities"][0]["missing_elements"])

    def test_subject_information_endpoint(self, client):
        activity = get_automated_decision_registry().register(
            AutomatedDecisionActivity(
                name="scoring",
                ground=Art22Ground.CONTRACT,
                human_intervention_channel="email",
                express_view_channel="form",
                contest_channel="appeal",
                logic_explanation="weighted score",
                significance_and_consequences="delays the application",
            )
        )
        body = client.get(
            f"/compliance/automated-decisions/{activity.id}/subject-information"
        ).json()
        assert body["logic"] == "weighted score"
        assert body["rights"]["contest_decision"] == "appeal"

    def test_unknown_activity_is_a_404(self, client):
        resp = client.get("/compliance/automated-decisions/nope/subject-information")
        assert resp.status_code == 404
