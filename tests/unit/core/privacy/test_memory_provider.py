"""Subject export and erasure of long-term chat memory, on both vector backends.

Chat memory writes one item per exchange into the shared ``agent_memory``
collection, stamped ``memory_scope = "user:<id>"``. These tests prove the DSR
provider reaches exactly that user's items and nothing else -- not another
user's, not a conversation's, not another tenant's -- on Qdrant and on pgvector,
each running its real provider code over a fake engine
(``agent_memory_backends``).

The trap they pin: Qdrant's ``scroll`` replaces a dict filter with the tenant
condition alone, so a scoped export built on a dict would return the whole
tenant. The Qdrant double here is the real provider, so it drops the dict too.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from agent_memory_backends import COLLECTION, Backend, payload_of
from qdrant_client.models import FieldCondition, Filter, MatchValue

from baselith.core.context import reset_tenant_context, set_tenant_context
from baselith.core.privacy import (
    DataProvider,
    DataProviderRegistry,
    DataSubjectService,
    RectificationProvider,
    RestrictionProvider,
    RetentionProvider,
    ScopedExportProvider,
)
from baselith.core.privacy import memory_provider as module
from baselith.core.privacy.memory_provider import (
    AgentMemoryDataProvider,
    scope_filter,
    user_scope,
)
from baselith.core.services.vectorstore.exceptions import VectorStoreError

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture(params=["qdrant", "pgvector"])
def backend(request: pytest.FixtureRequest) -> Iterator[Backend]:
    backend = Backend(request.param)
    # Tenant "acme" is the one the admin acts in; "globex" must never be reached.
    backend.add("acme", "user:alice", "alice-1 secret plan")
    backend.add("acme", "user:alice", "alice-2 diagnosis")
    backend.add("acme", "user:bob", "bob-1 salary")
    backend.add("acme", "user:alice2", "alice2-1 near miss")
    backend.add("acme", "conversation:alice", "anon-1 client chosen")
    backend.add("acme", None, "shared-1 tenant knowledge")
    backend.add("globex", "user:alice", "globex-alice-1 other tenant")
    backend.add("globex", "user:bob", "globex-bob-1 other tenant")
    token = set_tenant_context("acme")
    yield backend
    reset_tenant_context(token)
    backend.close()


@pytest.fixture
def provider(backend: Backend) -> AgentMemoryDataProvider:
    return AgentMemoryDataProvider(vector_service=backend.service)


def _contents(bundle: dict[str, Any]) -> set[str]:
    return {m["content"] for m in bundle["memories"]}


async def test_export_returns_only_the_subjects_items(
    provider: AgentMemoryDataProvider,
) -> None:
    bundle = await provider.export("alice")

    assert _contents(bundle) == {"alice-1 secret plan", "alice-2 diagnosis"}
    assert bundle["truncated"] is False
    # Nobody else's text reaches the bundle anywhere, not even in metadata.
    dump = json.dumps(bundle)
    for other in ("bob-1", "alice2-1", "anon-1", "shared-1", "globex"):
        assert other not in dump


async def test_the_ambient_tenant_is_the_only_tenant_reached(
    provider: AgentMemoryDataProvider,
) -> None:
    token = set_tenant_context("globex")
    try:
        bundle = await provider.export("alice")
    finally:
        reset_tenant_context(token)

    assert _contents(bundle) == {"globex-alice-1 other tenant"}


async def test_the_subject_id_is_matched_exactly(
    provider: AgentMemoryDataProvider,
) -> None:
    """``alice`` is not a prefix match for ``alice2``, nor ``ali`` for ``alice``."""
    assert _contents(await provider.export("alice2")) == {"alice2-1 near miss"}
    assert (await provider.export("ali"))["memories"] == []
    assert (await provider.export("conversation:alice"))["memories"] == []


async def test_a_record_names_the_memory_and_hides_internals(
    provider: AgentMemoryDataProvider,
) -> None:
    (record,) = (await provider.export("bob"))["memories"]

    assert record["content"] == "bob-1 salary"
    assert record["type"] == "episodic"
    assert record["kind"] == "exchange"
    assert record["created_at"] == "2026-12-01T10:00:00+00:00"
    assert record["document_id"] == "doc-bob-1 salary"
    assert record["metadata"]["memory_scope"] == "user:bob"
    assert record["metadata"]["intent"] == "qa"
    for internal in ("tenant_id", "text", "source", "score", "chunk_index"):
        assert internal not in record["metadata"]


async def test_export_pages_and_says_when_it_stopped(
    backend: Backend, provider: AgentMemoryDataProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(5):
        backend.add("acme", "user:carol", f"carol-{n}")
    monkeypatch.setattr(module, "_PAGE_SIZE", 2)

    everything = await provider.export("carol")
    assert len(everything["memories"]) == 5 and everything["truncated"] is False

    monkeypatch.setattr(module, "MAX_EXPORTED_MEMORIES", 5)
    assert (await provider.export("carol"))["truncated"] is False
    monkeypatch.setattr(module, "MAX_EXPORTED_MEMORIES", 4)
    capped = await provider.export("carol")
    assert len(capped["memories"]) == 4 and capped["truncated"] is True


async def test_erase_removes_only_the_subjects_items(
    backend: Backend, provider: AgentMemoryDataProvider
) -> None:
    before_other_tenant = backend.texts("globex")

    removed = await provider.erase("alice")

    assert removed == 2
    assert backend.texts("acme") == {
        "bob-1 salary",
        "alice2-1 near miss",
        "anon-1 client chosen",
        "shared-1 tenant knowledge",
    }
    assert backend.texts("globex") == before_other_tenant
    assert (await provider.export("alice"))["memories"] == []
    assert _contents(await provider.export("bob")) == {"bob-1 salary"}


async def test_erase_in_another_tenant_leaves_this_one_alone(
    backend: Backend, provider: AgentMemoryDataProvider
) -> None:
    token = set_tenant_context("globex")
    try:
        assert await provider.erase("alice") == 1
    finally:
        reset_tenant_context(token)

    assert backend.texts("globex") == {"globex-bob-1 other tenant"}
    assert "alice-1 secret plan" in backend.texts("acme")


async def test_erasing_nobody_deletes_nothing(
    backend: Backend, provider: AgentMemoryDataProvider
) -> None:
    before = backend.texts()
    invalidated: list[Any] = []
    backend.service.invalidate_search_cache = _record(invalidated)  # type: ignore[method-assign]

    assert await provider.erase("nobody") == 0

    assert backend.texts() == before
    assert invalidated == []


async def test_erase_invalidates_the_search_cache(
    backend: Backend, provider: AgentMemoryDataProvider
) -> None:
    invalidated: list[Any] = []
    backend.service.invalidate_search_cache = _record(invalidated)  # type: ignore[method-assign]

    await provider.erase("alice")

    assert invalidated == ["agent_memory"]


def _record(sink: list[Any]) -> Any:
    async def invalidate(collection_name: str | None = None) -> None:
        sink.append(collection_name)

    return invalidate


async def test_an_empty_subject_id_is_refused(
    provider: AgentMemoryDataProvider,
) -> None:
    with pytest.raises(ValueError):
        await provider.export("")
    with pytest.raises(ValueError):
        await provider.erase("")
    with pytest.raises(ValueError):
        user_scope("")


def test_the_scope_key_is_the_one_memory_stamps() -> None:
    from baselith.core.memory.mixins.search import SCOPE_METADATA_KEY

    assert module.SCOPE_KEY == SCOPE_METADATA_KEY


def test_the_provider_does_not_load_the_memory_package() -> None:
    """A privacy-enabled start must not pay for ~110 memory modules."""
    code = (
        "import sys; import baselith.core.privacy.memory_provider; "
        "sys.exit(1 if 'baselith.core.memory' in sys.modules else 0)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO_ROOT, timeout=120, check=False
    )

    assert result.returncode == 0


async def test_the_scope_is_the_one_the_orchestrator_stamps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from baselith.core.orchestration.mixins import _context_assembly

    monkeypatch.setattr(_context_assembly, "_caller_user_id", lambda: "u-17")

    assert _context_assembly.resolve_memory_scope(None).key == user_scope("u-17")


# -- the typed-filter trap ----------------------------------------------------


async def test_a_dict_filter_is_dropped_by_the_qdrant_provider() -> None:
    """The double reproduces the production behaviour the provider must avoid."""
    backend = Backend("qdrant")
    try:
        backend.add("acme", "user:alice", "alice-1")
        backend.add("acme", "user:bob", "bob-1")
        points, _ = await backend.provider.scroll(
            COLLECTION,
            limit=10,
            scroll_filter={"memory_scope": "user:alice"},
            tenant_id="acme",
        )
        assert {p.payload["text"] for p in points} == {"alice-1", "bob-1"}
    finally:
        backend.close()


def test_the_scope_filter_is_typed_when_qdrant_is_installed() -> None:
    flt = scope_filter("user:alice")

    assert isinstance(flt, Filter)
    assert flt.must == [
        FieldCondition(key="memory_scope", match=MatchValue(value="user:alice"))
    ]


def test_the_scope_filter_falls_back_to_a_dict_without_qdrant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import builtins

    real_import = builtins.__import__

    def no_qdrant(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("qdrant_client"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_qdrant)

    assert scope_filter("user:alice") == {"memory_scope": "user:alice"}


async def test_the_scope_reaches_qdrant_as_a_typed_condition() -> None:
    """If the filter regressed to a dict, this is the assertion that fails."""
    backend = Backend("qdrant")
    token = set_tenant_context("acme")
    try:
        backend.add("acme", "user:alice", "alice-1")
        backend.add("acme", "user:bob", "bob-1")
        provider = AgentMemoryDataProvider(vector_service=backend.service)

        await provider.export("alice")
        await provider.erase("alice")

        assert backend.client.scroll_filters
        for flt in backend.client.scroll_filters:
            assert isinstance(flt, Filter)
            assert FieldCondition(
                key="memory_scope", match=MatchValue(value="user:alice")
            ) in list(flt.must)
        (selector,) = backend.client.delete_selectors
        assert {c.key for c in selector.must} == {"memory_scope", "tenant_id"}
    finally:
        reset_tenant_context(token)
        backend.close()


async def test_a_dict_filter_would_still_not_widen_the_answer(
    backend: Backend, provider: AgentMemoryDataProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Second layer: every point is re-checked, so a dropped filter cannot leak."""
    monkeypatch.setattr(module, "scope_filter", lambda scope: {"memory_scope": scope})

    assert _contents(await provider.export("alice")) == {
        "alice-1 secret plan",
        "alice-2 diagnosis",
    }
    assert await provider.erase("alice") == 2
    assert "bob-1 salary" in backend.texts("acme")


# -- absence, failure and the service ----------------------------------------


async def test_a_missing_collection_is_an_empty_subject(
    backend: Backend, provider: AgentMemoryDataProvider
) -> None:
    backend.drop_collection()

    assert await provider.export("alice") == {"memories": [], "truncated": False}
    assert await provider.erase("alice") == 0


async def test_an_unreachable_qdrant_is_a_failure_not_an_empty_answer() -> None:
    backend = Backend("qdrant")
    token = set_tenant_context("acme")
    try:
        backend.client.unreachable = True
        provider = AgentMemoryDataProvider(vector_service=backend.service)
        with pytest.raises(VectorStoreError, match="qdrant down"):
            await provider.export("alice")
        with pytest.raises(VectorStoreError, match="qdrant down"):
            await provider.erase("alice")
    finally:
        reset_tenant_context(token)
        backend.close()


class _DownService:
    """A vector service whose store is unreachable."""

    def __init__(self) -> None:
        self.provider = type("P", (), {"delete_by_filter": self._boom})()

    async def _boom(self, **_: Any) -> None:
        raise VectorStoreError("down")

    async def scroll(self, **_: Any) -> Any:
        raise VectorStoreError("down")

    async def invalidate_search_cache(self, *_: Any) -> None:
        return None


async def test_the_dsr_service_lists_an_unreachable_store_as_failed() -> None:
    registry = DataProviderRegistry()
    registry.register(AgentMemoryDataProvider(vector_service=_DownService()))
    service = DataSubjectService(registry)

    report = await service.erase_subject("alice")
    bundle = await service.export_subject("alice")

    assert report.failed == ["agent_memory"]
    assert "agent_memory" not in report.erased
    assert bundle.data["agent_memory"] == {"error": "export_failed"}


async def test_a_failed_delete_after_a_successful_read_is_a_failure(
    backend: Backend, provider: AgentMemoryDataProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(**_: Any) -> None:
        raise VectorStoreError("write refused")

    monkeypatch.setattr(backend.provider, "delete_by_filter", refuse)

    with pytest.raises(VectorStoreError):
        await provider.erase("alice")
    assert "alice-1 secret plan" in backend.texts("acme")


async def test_a_backend_that_cannot_delete_by_filter_raises() -> None:
    class NoDelete:
        provider = object()

    provider = AgentMemoryDataProvider(vector_service=NoDelete())

    with pytest.raises(NotImplementedError):
        await provider.erase("alice")


async def test_the_registered_provider_answers_through_the_dsr_service(
    backend: Backend, provider: AgentMemoryDataProvider
) -> None:
    registry = DataProviderRegistry()
    registry.register(provider)
    service = DataSubjectService(registry)

    bundle = await service.export_subject("alice")
    report = await service.erase_subject("alice")

    assert len(bundle.data["agent_memory"]["memories"]) == 2
    assert report.erased == {"agent_memory": 2}
    assert report.failed == []


def test_it_offers_export_and_erasure_and_no_other_right() -> None:
    provider = AgentMemoryDataProvider(vector_service=object())

    assert isinstance(provider, DataProvider)
    assert provider.name == "agent_memory"
    for optional in (
        RetentionProvider,
        RectificationProvider,
        RestrictionProvider,
        ScopedExportProvider,
    ):
        assert not isinstance(provider, optional)


def test_payload_of_matches_what_the_memory_provider_writes() -> None:
    """The fixtures use the real writer's payload keys, so the tests mean it."""
    from baselith.core.memory.providers import VectorMemoryProvider
    from baselith.core.memory.types import MemoryItem, MemoryType

    doc = VectorMemoryProvider._to_document(
        MemoryItem(
            content="x",
            memory_type=MemoryType.EPISODIC,
            metadata={"kind": "exchange", "memory_scope": "user:a"},
        )
    )

    assert set(doc.metadata) <= set(payload_of("t", "user:a", "x")) | {"score"}
