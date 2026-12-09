"""Qdrant scalar quantization and ``hnsw_ef`` are opt-in and invisible when off."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from qdrant_client.models import ScalarQuantization, SearchParams

from baselith.core.config.vectorstore import VectorStoreConfig
from baselith.core.services.vectorstore.providers import _qdrant_options as options

pytestmark = [pytest.mark.unit]


def _configure(monkeypatch: pytest.MonkeyPatch, **settings: Any) -> None:
    monkeypatch.setattr(
        options, "get_vectorstore_config", lambda: VectorStoreConfig(**settings)
    )


def test_both_options_are_off_by_default() -> None:
    config = VectorStoreConfig()
    assert config.qdrant_quantization == "none" and config.qdrant_hnsw_ef == 0


def test_with_defaults_nothing_is_added_to_any_call(monkeypatch) -> None:
    _configure(monkeypatch)
    assert options.collection_options() == {}
    kwargs: dict[str, Any] = {"score_threshold": 0.5}
    assert options.apply_search_defaults(kwargs) == {"score_threshold": 0.5}


def test_scalar_quantization_builds_an_int8_ram_resident_config(monkeypatch) -> None:
    _configure(monkeypatch, qdrant_quantization="scalar")
    (config,) = options.collection_options().values()
    assert isinstance(config, ScalarQuantization)
    assert config.scalar.type.value == "int8" and config.scalar.always_ram is True


def test_hnsw_ef_becomes_search_params(monkeypatch) -> None:
    _configure(monkeypatch, qdrant_hnsw_ef=128)
    assert options.apply_search_defaults({})["search_params"] == SearchParams(
        hnsw_ef=128
    )


def test_a_callers_own_search_params_win(monkeypatch) -> None:
    _configure(monkeypatch, qdrant_hnsw_ef=128)
    mine = SearchParams(exact=True)
    assert (
        options.apply_search_defaults({"search_params": mine})["search_params"] is mine
    )


@patch("baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient")
async def test_the_provider_passes_both_through(mock_client, monkeypatch) -> None:
    _configure(monkeypatch, qdrant_quantization="scalar", qdrant_hnsw_ef=64)
    client = MagicMock()
    client.collection_exists = AsyncMock(return_value=False)
    client.create_collection = AsyncMock()
    client.create_payload_index = AsyncMock()
    client.query_points = AsyncMock(return_value=MagicMock(points=[]))
    mock_client.return_value = client

    from baselith.core.services.vectorstore.providers.qdrant_provider import (
        QdrantProvider,
    )

    provider = QdrantProvider()
    monkeypatch.setattr(provider, "collection_exists", AsyncMock(return_value=False))
    await provider.create_collection("docs", 8)
    await provider.search("docs", [0.1] * 8, limit=3)

    assert isinstance(
        client.create_collection.call_args.kwargs["quantization_config"],
        ScalarQuantization,
    )
    assert client.query_points.call_args.kwargs["search_params"].hnsw_ef == 64
