"""The admin route answers a same-version overwrite as a 409, with the app's handlers."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import baselith.plugins.api_routers.routes.prompts as prompts_module
from baselith.core.api.errors import install_error_handlers
from baselith.core.prompts.registry import PromptRegistry
from baselith.core.prompts.sync import PromptSynchronizer
from baselith.plugins.api_routers.routes.admin import verify_credentials
from baselith.plugins.api_routers.routes.prompts import router
from tests.unit.core.prompts.test_prompt_immutability import _Backend

pytestmark = [pytest.mark.unit]


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    registry = PromptRegistry()
    syncer = PromptSynchronizer(registry=registry, backend=_Backend())
    monkeypatch.setattr(prompts_module, "get_prompt_synchronizer", lambda: syncer)
    monkeypatch.setattr(prompts_module, "get_prompt_registry", lambda: registry)
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(router)
    app.dependency_overrides[verify_credentials] = lambda: "admin"
    return TestClient(app)


def test_reposting_the_production_version_with_a_new_template_is_a_409(
    client: TestClient,
) -> None:
    first = client.post(
        "/prompts/system/versions",
        json={"version": "1", "template": "careful", "labels": ["production"]},
    )
    assert first.status_code == 201

    second = client.post(
        "/prompts/system/versions", json={"version": "1", "template": "pirate"}
    )

    assert second.status_code == 409
    assert second.json()["code"] == "conflict"
    listing = client.get("/prompts").json()
    assert listing["prompts"][0]["labels"] == {"production": "1"}


def test_reposting_identical_content_is_still_a_201(client: TestClient) -> None:
    body = {"version": "1", "template": "careful", "labels": ["production"]}
    assert client.post("/prompts/system/versions", json=body).status_code == 201

    assert client.post("/prompts/system/versions", json=body).status_code == 201
