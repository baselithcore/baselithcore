"""The boot-time embedder warm-up runs only where something will embed."""

from __future__ import annotations

import sys

import pytest

from baselith.core.api.startup_checks import warm_memory_embedder
from baselith.core.config.memory import MemoryRuntimeConfig


@pytest.fixture
def loads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the embedder loads instead of loading a model."""
    import baselith.core.nlp.models  # noqa: F401  (the module the warm-up reads)

    calls: list[str] = []
    monkeypatch.setattr(
        sys.modules["baselith.core.nlp.models"],
        "get_embedder",
        lambda *_a, **_k: calls.append("load"),
    )
    return calls


def _persistence(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    monkeypatch.setattr(
        "baselith.core.config.memory.get_memory_runtime_config",
        lambda: MemoryRuntimeConfig(persistence_enabled=enabled),
    )


@pytest.mark.parametrize(
    ("resources", "persistence", "expected"),
    [
        ({"memory"}, True, 1),
        # In-process memory is searched by substring: nothing would embed.
        ({"memory"}, False, 0),
        # The hierarchical tiers embed in-process, whatever the persistence.
        ({"hierarchical_memory"}, False, 1),
        ({"memory", "hierarchical_memory"}, False, 1),
        ({"postgres"}, True, 0),
    ],
)
async def test_the_model_is_loaded_only_for_a_tier_that_embeds(
    monkeypatch: pytest.MonkeyPatch,
    loads: list[str],
    resources: set[str],
    persistence: bool,
    expected: int,
) -> None:
    _persistence(monkeypatch, persistence)

    await warm_memory_embedder(resources)

    assert len(loads) == expected


async def test_an_unreadable_configuration_never_stops_the_boot(
    monkeypatch: pytest.MonkeyPatch, loads: list[str]
) -> None:
    def _broken() -> MemoryRuntimeConfig:
        raise ValueError("MEMORY_PERSISTENCE_ENABLED")

    monkeypatch.setattr(
        "baselith.core.config.memory.get_memory_runtime_config", _broken
    )

    await warm_memory_embedder({"memory"})

    assert loads == []


async def test_a_process_without_a_memory_tier_does_not_import_the_warmup(
    monkeypatch: pytest.MonkeyPatch, loads: list[str]
) -> None:
    name = "baselith.core.api._embedder_warmup"
    monkeypatch.delitem(sys.modules, name, raising=False)

    await warm_memory_embedder({"postgres"})

    assert name not in sys.modules
    assert loads == []
