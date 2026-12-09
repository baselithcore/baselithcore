"""``POST /feedback`` bounds ``sources`` before it fans out to the graph.

``FeedbackRequest.sources`` had no ``max_length``, so one request could carry as
many references as the body-size limit allowed, and each distinct
``document_id`` became a graph write on the default executor. Both branches of
the route (the model, and the legacy fallback for non-conforming payloads) now
refuse an oversized list or an oversized field with ``422``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

import baselith.plugins.api_routers.routes.feedback as feedback_module
from baselith.core.middleware import require_user
from baselith.core.models.chat import (
    MAX_FEEDBACK_SOURCES,
    MAX_SOURCE_ID_CHARS,
    MAX_SOURCE_KEYS,
    MAX_SOURCE_LOCATOR_CHARS,
    MAX_SOURCE_TITLE_CHARS,
    FeedbackRequest,
)

pytestmark = [pytest.mark.unit]

BASE: dict[str, Any] = {"query": "q", "answer": "a", "feedback": "positive"}


def _sources(count: int) -> list[dict[str, Any]]:
    return [{"document_id": f"doc-{i}", "title": f"Doc {i}"} for i in range(count)]


@pytest.fixture
def service(monkeypatch):
    stub = SimpleNamespace(insert_feedback=AsyncMock())
    monkeypatch.setattr(feedback_module, "get_feedback_service", lambda: stub)
    return stub


@pytest.fixture
def client(service):
    app = FastAPI()
    app.include_router(feedback_module.router)
    app.dependency_overrides[require_user] = lambda: "user"
    return TestClient(app)


# ----------------------------------------------------------------- the model


def test_the_model_takes_exactly_the_cap_and_no_more():
    FeedbackRequest(**BASE, sources=_sources(MAX_FEEDBACK_SOURCES))
    with pytest.raises(ValidationError):
        FeedbackRequest(**BASE, sources=_sources(MAX_FEEDBACK_SOURCES + 1))


@pytest.mark.parametrize(
    "source",
    [
        {"document_id": "d" * (MAX_SOURCE_ID_CHARS + 1)},
        {"title": "t" * (MAX_SOURCE_TITLE_CHARS + 1)},
        {"url": "u" * (MAX_SOURCE_LOCATOR_CHARS + 1)},
        {"path": "p" * (MAX_SOURCE_LOCATOR_CHARS + 1)},
        # The free-form variant is held to the same per-field limits.
        {"document_id": "d" * (MAX_SOURCE_ID_CHARS + 1), "extra": 1},
        {"source": "s" * (MAX_SOURCE_LOCATOR_CHARS + 1)},
        {f"k{i}": i for i in range(MAX_SOURCE_KEYS + 1)},
        {"k" * 200: 1},
        {"nested": ["x" * 100] * 100},
    ],
)
def test_an_oversized_source_field_is_refused(source):
    with pytest.raises(ValidationError):
        FeedbackRequest(**BASE, sources=[source])


def test_real_source_shapes_keep_working():
    sources = [
        # What the RAG answer path returns (and a widget echoes back).
        {
            "document_id": "9f2c-aa",
            "origin": "filesystem",
            "score": 0.83,
            "title": "Runbook",
            "path": "docs/runbook.md",
            "source_type": "path",
        },
        {"source": "https://example.com/a", "title": "A", "document_id": None},
        {"document_id": "d" * MAX_SOURCE_ID_CHARS},
        {"url": "https://example.com/" + "a" * 1000},
    ]
    request = FeedbackRequest(**BASE, sources=sources)
    assert len(request.sources or []) == len(sources)


# ------------------------------------------------------------ the route, 422


def test_the_route_accepts_the_cap(client, service):
    resp = client.post(
        "/feedback", json={**BASE, "sources": _sources(MAX_FEEDBACK_SOURCES)}
    )
    assert resp.status_code == 200
    stored = service.insert_feedback.await_args.kwargs["sources"]
    assert len(stored) == MAX_FEEDBACK_SOURCES


def test_the_route_refuses_one_more_than_the_cap(client, service):
    resp = client.post(
        "/feedback", json={**BASE, "sources": _sources(MAX_FEEDBACK_SOURCES + 1)}
    )
    assert resp.status_code == 422
    service.insert_feedback.assert_not_awaited()


def test_the_legacy_fallback_branch_is_bounded_too(client, service):
    """An empty ``query`` fails the model and takes the legacy branch."""
    payload = {**BASE, "query": "", "sources": _sources(MAX_FEEDBACK_SOURCES + 1)}
    resp = client.post("/feedback", json=payload)
    assert resp.status_code == 422
    service.insert_feedback.assert_not_awaited()


def test_the_legacy_branch_still_takes_a_bounded_list(client, service):
    payload = {**BASE, "query": "", "sources": _sources(MAX_FEEDBACK_SOURCES)}
    assert client.post("/feedback", json=payload).status_code == 200


@pytest.mark.parametrize("query", ["q", ""])  # model branch, legacy branch
def test_an_oversized_field_is_refused_on_both_branches(client, service, query):
    payload = {
        **BASE,
        "query": query,
        "sources": [{"document_id": "d" * (MAX_SOURCE_ID_CHARS + 1)}],
    }
    assert client.post("/feedback", json=payload).status_code == 422
    service.insert_feedback.assert_not_awaited()


def test_the_legacy_branch_refuses_a_lone_oversized_source_object(client, service):
    """The fallback also reads a single dict as a one-element list."""
    payload = {
        **BASE,
        "query": "",
        "sources": {"title": "t" * (MAX_SOURCE_TITLE_CHARS + 1)},
    }
    assert client.post("/feedback", json=payload).status_code == 422


def test_the_refusal_does_not_echo_the_input_back(client):
    marker = "SECRET-MARKER-" + "z" * 600
    resp = client.post(
        "/feedback",
        json={**BASE, "sources": [{"title": marker}]},
    )
    assert resp.status_code == 422
    assert "SECRET-MARKER" not in resp.text


def test_a_422_for_a_bad_rating_does_not_echo_the_sources_either(client):
    marker = "SECRET-MARKER-" + "z" * 600
    resp = client.post(
        "/feedback",
        json={**BASE, "feedback": "maybe", "sources": [{"title": marker}]},
    )
    assert resp.status_code == 422
    assert "SECRET-MARKER" not in resp.text


def test_a_payload_the_old_route_took_is_still_taken(client, service):
    payload = {
        **BASE,
        "conversation_id": "c-1",
        "comment": "thanks",
        "sources": [{"title": "Doc", "url": None}, {"document_id": "d1"}],
    }
    resp = client.post("/feedback", json=payload)
    assert resp.status_code == 200
    assert resp.json()["received"]["sources"] == [
        {"title": "Doc"},
        {"document_id": "d1"},
    ]
