"""The prompts route hands the authenticated admin to the registry as the actor.

The registry audits every change of the text behind a label; without the actor
the record names the request's user or nothing.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from baselith.plugins.api_routers.routes import prompts as prompts_route
from baselith.plugins.api_routers.routes.admin import verify_credentials


@pytest.fixture
def client_and_sync(monkeypatch):
    synchronizer = MagicMock()
    synchronizer.push_version = AsyncMock()
    synchronizer.push_label = AsyncMock()
    monkeypatch.setattr(prompts_route, "_require_synchronizer", lambda: synchronizer)
    app = FastAPI()
    app.include_router(prompts_route.router)
    app.dependency_overrides[verify_credentials] = lambda: "ops-admin"
    return TestClient(app), synchronizer


def test_register_version_passes_the_admin_as_actor(client_and_sync):
    client, synchronizer = client_and_sync

    response = client.post(
        "/prompts/greeting/versions",
        json={"version": "2", "template": "Hello {name}", "variables": ["name"]},
    )

    assert response.status_code == 201
    assert synchronizer.push_version.await_args.kwargs["actor"] == "ops-admin"


def test_promote_label_passes_the_admin_as_actor(client_and_sync):
    client, synchronizer = client_and_sync

    response = client.post("/prompts/greeting/labels/production", json={"version": "2"})

    assert response.status_code == 200
    assert synchronizer.push_label.await_args.kwargs["actor"] == "ops-admin"
