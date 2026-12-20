"""Chat memory must be reachable from a data-subject request when privacy is on.

The orchestrator persists every exchange of an authenticated caller. If the memory
provider is not attached to the DSR registry, an access or erasure request
completes with a clean report while that log stays in the vector store.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI

from baselith.core.api._regulatory_startup import (
    register_memory_provider,
    start_regulatory_subsystems,
)
from baselith.core.config.memory import MemoryRuntimeConfig
from baselith.core.config.overrides import override_config
from baselith.core.config.privacy import PrivacyConfig
from baselith.core.privacy import get_data_subject_service
from baselith.core.privacy.memory_provider import AgentMemoryDataProvider

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    """The registry is process-global: leave no provider behind."""
    registry = get_data_subject_service().registry
    registry.unregister("agent_memory")
    yield
    registry.unregister("agent_memory")


def _registered() -> object | None:
    return get_data_subject_service().registry.get("agent_memory")


def test_nothing_is_registered_while_privacy_is_disabled() -> None:
    with override_config(PrivacyConfig(enabled=False)):
        register_memory_provider()

    assert _registered() is None


def test_it_is_registered_when_privacy_and_persistence_are_on() -> None:
    with override_config(
        PrivacyConfig(enabled=True), MemoryRuntimeConfig(persistence_enabled=True)
    ):
        register_memory_provider()

    assert isinstance(_registered(), AgentMemoryDataProvider)


def test_nothing_is_registered_when_memory_is_not_persisted() -> None:
    """With persistence off nothing reaches the vector store, which may not exist."""
    with override_config(
        PrivacyConfig(enabled=True), MemoryRuntimeConfig(persistence_enabled=False)
    ):
        register_memory_provider()

    assert _registered() is None


def test_registration_is_idempotent() -> None:
    with override_config(
        PrivacyConfig(enabled=True), MemoryRuntimeConfig(persistence_enabled=True)
    ):
        register_memory_provider()
        register_memory_provider()

    providers = get_data_subject_service().registry.all()
    assert [p.name for p in providers].count("agent_memory") == 1


def test_registering_builds_no_vector_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """The service is resolved on first use, never at startup."""

    def refuse() -> None:
        raise AssertionError("the vector service was resolved at registration")

    monkeypatch.setattr(
        "baselith.core.services.vectorstore.service.get_vectorstore_service", refuse
    )

    with override_config(
        PrivacyConfig(enabled=True), MemoryRuntimeConfig(persistence_enabled=True)
    ):
        register_memory_provider()

    assert _registered() is not None


def test_a_failing_registration_never_blocks_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(provider: object) -> None:
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr("baselith.core.privacy.register_data_provider", boom)

    with override_config(
        PrivacyConfig(enabled=True), MemoryRuntimeConfig(persistence_enabled=True)
    ):
        register_memory_provider()

    assert _registered() is None


def test_the_startup_sequence_registers_it() -> None:
    with override_config(
        PrivacyConfig(enabled=True), MemoryRuntimeConfig(persistence_enabled=True)
    ):
        start_regulatory_subsystems(FastAPI())

    assert isinstance(_registered(), AgentMemoryDataProvider)
