"""The start-up indexing run has nobody's tenant; it must still index."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import Response

import baselith.core.services.bootstrap as bootstrap_module
from baselith.core import context
from baselith.core.config.platform_tenant import get_platform_config
from baselith.core.services.bootstrap import IndexBootstrapper
from baselith.core.services.indexing.service import IndexingService
from baselith.core.services.indexing.state import IndexingStats
from baselith.core.services.vectorstore.providers.qdrant_provider import QdrantProvider
from baselith.plugins.api_routers.routes import status as status_routes
from tests.integration.index_contract import Deployment, FakeRedis, tenant
from tests.integration.passage_contract import WordEmbedder


@pytest.fixture
def unbound(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Strict isolation and no tenant, which is how the lifespan calls it."""
    token = context._tenant_context.set(None)
    monkeypatch.setattr(
        context, "get_app_config", lambda: SimpleNamespace(strict_tenant_isolation=True)
    )
    monkeypatch.setattr(
        "baselith.core.graph.graph_db", SimpleNamespace(is_enabled=lambda: False)
    )
    monkeypatch.setattr(bootstrap_module, "_build_bootstrap_lock", lambda: None)
    yield
    context._tenant_context.reset(token)


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Deployment]:
    provider = QdrantProvider(mode="embedded")
    yield Deployment(provider, "docs", tmp_path / "documents")
    await provider.client.close()


def _bootstrapper(tmp_path: Path) -> IndexBootstrapper:
    return IndexBootstrapper(
        enabled=True, sentinel_path=tmp_path / "s", state_path=tmp_path / "st"
    )


async def _start(monkeypatch: pytest.MonkeyPatch, instance: IndexBootstrapper) -> None:
    monkeypatch.setattr(bootstrap_module, "bootstrapper", instance)
    await bootstrap_module.ensure_startup_bootstrap()
    task = instance._task
    assert task is not None
    await task


@pytest.mark.usefixtures("unbound")
async def test_the_first_start_fills_the_index_of_the_platform_tenant(
    app: Deployment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.write("refund.md", "Refunds take thirty days.")
    monkeypatch.setattr(get_platform_config(), "platform_tenant_id", "platform")
    store = app.store()
    store.config.index_batch_size = store.config.index_max_concurrency = 4
    service = IndexingService(
        vectorstore_service=store, embedder=WordEmbedder(), config=store.config
    )
    service._store._redis = FakeRedis()
    monkeypatch.setattr(bootstrap_module, "get_indexing_service", lambda: service)
    monkeypatch.setattr(
        "baselith.core.doc_sources.create_document_sources",
        lambda: [("filesystem", app.source())],
    )

    instance = _bootstrapper(tmp_path)
    await _start(monkeypatch, instance)

    status = instance.status()
    assert status["bootstrapped"] is True and status["error"] is None
    assert status["last_new_documents"] == 1
    assert not context.tenant_is_bound()
    with tenant("platform"):
        assert await app.texts() == ["Refunds take thirty days."]
        # An operator's run maintains the same index.
        await instance.schedule_manual()
        assert instance._task is not None
        await instance._task
    assert instance.status()["last_new_documents"] == 0


async def test_a_requested_run_keeps_the_tenant_of_the_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    class Indexing:
        async def index_documents(self, incremental: bool = True) -> IndexingStats:
            seen.append(context.get_current_tenant_id())
            return IndexingStats()

    monkeypatch.setattr(bootstrap_module, "get_indexing_service", Indexing)
    with tenant("acme"):
        await _bootstrapper(tmp_path)._run("incremental")
    assert seen == ["acme"]


@pytest.mark.usefixtures("unbound")
@pytest.mark.parametrize("outcome", ["raises", "partial", "fine"])
async def test_the_outcome_shows_in_the_status_and_in_readiness(
    outcome: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stats = IndexingStats(skipped_documents=1)
    if outcome == "partial":
        stats.incomplete_sources["web"] = "could not read https://example.test/"

    class Indexing:
        async def index_documents(self, incremental: bool = True) -> IndexingStats:
            if outcome == "raises":
                raise OSError("store is down")
            return stats

    async def up() -> bool:
        return True

    monkeypatch.setattr(bootstrap_module, "get_indexing_service", Indexing)
    for probe in ("_check_database", "_check_redis", "_check_vectorstore"):
        monkeypatch.setattr(status_routes, probe, up)
    status_routes.reset_readiness_cache()
    instance = _bootstrapper(tmp_path)
    await _start(monkeypatch, instance)

    error: Any = instance.status()["error"]
    expected = {"raises": "store is down", "partial": "web: could not read"}
    assert (expected[outcome] in error) if outcome in expected else error is None
    body = await status_routes.readiness(Response())
    status_routes.reset_readiness_cache()
    # Visible, never gating: the chat still answers without documents.
    assert body["status"] == "ready"
    assert body["services"]["index"] is (outcome == "fine")  # type: ignore[index]
    assert "example.test" not in str(body)
