"""The graph write behind ``insert_feedback`` is concurrency-bounded.

Every distinct ``document_id`` cited by a feedback row becomes one blocking
graph call on the default thread pool. They were all gathered at once, so one
request citing N documents occupied N executor threads, starving every other
``asyncio.to_thread`` caller in the process for as long as the graph took.
"""

from __future__ import annotations

import threading
import time
from contextlib import asynccontextmanager
from typing import Any

import pytest

from baselith.core.db import feedback as fb


class _Cursor:
    async def execute(self, *_a: Any, **_k: Any) -> None:
        return None


class _Conn:
    @asynccontextmanager
    async def cursor(self, **_k: Any):
        yield _Cursor()


@asynccontextmanager
async def _connection():
    yield _Conn()


class _SlowGraph:
    """Records how many calls were in flight at once (it runs in threads)."""

    def __init__(self, delay: float = 0.02, fail_for: set[str] | None = None) -> None:
        self.delay = delay
        self.fail_for = fail_for or set()
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.seen: list[str] = []

    def record_document_feedback(
        self, doc_id: str, feedback: str, comment: str | None
    ) -> None:
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            time.sleep(self.delay)
            if doc_id in self.fail_for:
                raise RuntimeError("graph down")
        finally:
            with self.lock:
                self.active -= 1
                self.seen.append(doc_id)


@pytest.fixture
def graph(monkeypatch):
    stub = _SlowGraph()
    monkeypatch.setattr(fb, "get_async_connection", _connection)
    monkeypatch.setattr(fb, "get_current_tenant_id", lambda: "t1")
    monkeypatch.setattr(fb, "graph_db", stub)
    return stub


def _cited(count: int) -> list[dict[str, str]]:
    return [{"document_id": f"doc-{i}"} for i in range(count)]


async def test_the_fan_out_never_exceeds_the_concurrency_bound(graph, monkeypatch):
    monkeypatch.setattr(fb, "GRAPH_FEEDBACK_CONCURRENCY", 2)

    await fb.insert_feedback("q", "a", "positive", sources=_cited(20))

    assert graph.peak <= 2
    assert sorted(graph.seen) == sorted(f"doc-{i}" for i in range(20))  # none dropped


async def test_the_default_bound_is_small_and_applied(graph):
    assert 1 <= fb.GRAPH_FEEDBACK_CONCURRENCY <= 16

    await fb.insert_feedback("q", "a", "positive", sources=_cited(40))

    assert graph.peak <= fb.GRAPH_FEEDBACK_CONCURRENCY
    assert len(graph.seen) == 40


async def test_one_failing_document_does_not_stop_the_others(graph, monkeypatch):
    monkeypatch.setattr(fb, "GRAPH_FEEDBACK_CONCURRENCY", 2)
    graph.fail_for = {"doc-3"}

    await fb.insert_feedback("q", "a", "negative", sources=_cited(8))

    assert len(graph.seen) == 8
