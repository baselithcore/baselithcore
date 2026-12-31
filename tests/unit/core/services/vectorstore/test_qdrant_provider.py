"""
Tests for baselith/core/services/vectorstore/providers/qdrant_provider.py

Tests QdrantProvider with mocked AsyncQdrant client.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class TestQdrantProviderInit:
    """Tests for QdrantProvider initialization."""

    @patch(
        "baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient"
    )
    def test_init_with_defaults(self, mock_qdrant_client):
        """Verify provider initializes with default settings."""
        mock_client = AsyncMock()
        mock_qdrant_client.return_value = mock_client

        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        provider = QdrantProvider()

        mock_qdrant_client.assert_called_once_with(
            host="localhost",
            port=6333,
            grpc_port=None,
            prefer_grpc=False,
            api_key=None,
            https=False,
            timeout=None,
        )
        assert provider.client is mock_client

    @patch(
        "baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient"
    )
    def test_embedded_with_path_persists_on_disk(self, mock_qdrant_client):
        """Regression: an on-disk embedded store was passed as ``location``,
        which qdrant_client treats as a URL — the provider then dialled a
        server named "/app/data/qdrant" and every call failed with "Name or
        service not known". Persistence goes through ``path``."""
        mock_qdrant_client.return_value = AsyncMock()

        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        QdrantProvider(mode="embedded", path="/app/data/qdrant")

        mock_qdrant_client.assert_called_once_with(path="/app/data/qdrant")

    @patch(
        "baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient"
    )
    def test_embedded_without_path_is_in_memory(self, mock_qdrant_client):
        mock_qdrant_client.return_value = AsyncMock()

        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        QdrantProvider(mode="embedded")

        mock_qdrant_client.assert_called_once_with(location=":memory:")

    @patch(
        "baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient"
    )
    def test_init_with_auth_tls_and_timeout(self, mock_qdrant_client):
        """Managed/remote Qdrant needs an API key, TLS and a deadline: the
        client used to be built with none of the three, so a hung Qdrant
        stalled callers and a remote instance could not be used safely."""
        mock_qdrant_client.return_value = AsyncMock()

        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        QdrantProvider(
            host="qdrant.example.com",
            api_key="secret-key",
            https=True,
            timeout=12.5,
        )

        kwargs = mock_qdrant_client.call_args.kwargs
        assert kwargs["api_key"] == "secret-key"
        assert kwargs["https"] is True
        assert kwargs["timeout"] == 12.5

    @patch(
        "baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient"
    )
    def test_init_with_custom_settings(self, mock_qdrant_client):
        """Verify provider initializes with custom settings."""
        mock_client = AsyncMock()
        mock_qdrant_client.return_value = mock_client

        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        provider = QdrantProvider(
            host="qdrant.example.com",
            port=6334,
            grpc_port=6335,
            prefer_grpc=True,
        )

        assert provider.host == "qdrant.example.com"
        assert provider.port == 6334
        assert provider.grpc_port == 6335
        assert provider.prefer_grpc is True

    @patch(
        "baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient"
    )
    def test_init_raises_on_connection_error(self, mock_qdrant_client):
        """Verify provider raises VectorStoreError on connection failure."""
        mock_qdrant_client.side_effect = Exception("Connection refused")

        from baselith.core.services.vectorstore.exceptions import VectorStoreError
        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        with pytest.raises(VectorStoreError) as exc_info:
            QdrantProvider()

        assert "initialization failed" in str(exc_info.value)


@pytest.mark.asyncio
class TestQdrantProviderCreateCollection:
    """Tests for QdrantProvider.create_collection method."""

    @patch(
        "baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient"
    )
    async def test_create_collection_basic(self, mock_qdrant_client):
        """Verify create_collection creates collection with defaults."""
        mock_client = AsyncMock()
        mock_qdrant_client.return_value = mock_client

        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        provider = QdrantProvider()
        await provider.create_collection("test_collection", vector_size=384)

        mock_client.create_collection.assert_called_once()
        call_kwargs = mock_client.create_collection.call_args[1]
        assert call_kwargs["collection_name"] == "test_collection"

    @patch(
        "baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient"
    )
    async def test_create_collection_raises_on_error(self, mock_qdrant_client):
        """Verify create_collection raises VectorStoreError on generic failure."""
        mock_client = AsyncMock()
        mock_client.create_collection.side_effect = Exception("Connection error")
        mock_qdrant_client.return_value = mock_client
        mock_client.get_collections.return_value = MagicMock(collections=[])

        from baselith.core.services.vectorstore.exceptions import VectorStoreError
        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        provider = QdrantProvider()

        with pytest.raises(VectorStoreError) as exc_info:
            await provider.create_collection("test_collection", vector_size=384)

        assert "Collection creation failed" in str(exc_info.value)

    @patch(
        "baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient"
    )
    async def test_create_collection_idempotent(self, mock_qdrant_client):
        """Verify create_collection ignores 'already exists' errors."""
        mock_client = AsyncMock()
        mock_client.create_collection.side_effect = Exception(
            "Collection already exists"
        )
        mock_qdrant_client.return_value = mock_client
        mock_client.get_collections.return_value = MagicMock(collections=[])

        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        provider = QdrantProvider()

        # Should NOT raise exception
        await provider.create_collection("test_collection", vector_size=384)

        mock_client.create_collection.assert_called_once()


@pytest.mark.asyncio
class TestQdrantProviderUpsert:
    """Tests for QdrantProvider.upsert method."""

    @patch(
        "baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient"
    )
    async def test_upsert_points(self, mock_qdrant_client):
        """Verify upsert inserts points correctly."""
        mock_client = AsyncMock()
        mock_qdrant_client.return_value = mock_client

        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        provider = QdrantProvider()
        points = [
            {"id": 1, "vector": [0.1, 0.2, 0.3], "payload": {"text": "hello"}},
            {"id": 2, "vector": [0.4, 0.5, 0.6], "payload": {"text": "world"}},
        ]

        await provider.upsert("test_collection", points)

        mock_client.upsert.assert_called_once()
        call_kwargs = mock_client.upsert.call_args[1]
        assert call_kwargs["collection_name"] == "test_collection"
        assert len(call_kwargs["points"]) == 2

    @patch(
        "baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient"
    )
    async def test_upsert_with_wait_false(self, mock_qdrant_client):
        """Verify upsert respects wait parameter."""
        mock_client = AsyncMock()
        mock_qdrant_client.return_value = mock_client

        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        provider = QdrantProvider()
        points = [{"id": 1, "vector": [0.1, 0.2, 0.3]}]

        await provider.upsert("test_collection", points, wait=False)

        call_kwargs = mock_client.upsert.call_args[1]
        assert call_kwargs["wait"] is False

    @patch(
        "baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient"
    )
    async def test_upsert_raises_on_error(self, mock_qdrant_client):
        """Verify upsert raises VectorStoreError on failure."""
        mock_client = AsyncMock()
        mock_client.upsert.side_effect = Exception("Insert failed")
        mock_qdrant_client.return_value = mock_client

        from baselith.core.services.vectorstore.exceptions import VectorStoreError
        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        provider = QdrantProvider()

        with pytest.raises(VectorStoreError) as exc_info:
            await provider.upsert("test_collection", [{"id": 1, "vector": [0.1]}])

        assert "Upsert failed" in str(exc_info.value)


class TestQdrantProviderRetrieve:
    """Tests for QdrantProvider.retrieve method."""

    @patch(
        "baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient"
    )
    async def test_retrieve_without_a_tenant_asks_for_the_ids(self, mock_qdrant_client):
        """Verify an unscoped retrieve passes the ids straight to the client."""
        mock_client = AsyncMock()
        mock_client.retrieve.return_value = ["record"]
        mock_qdrant_client.return_value = mock_client

        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        result = await QdrantProvider().retrieve("docs", [1, "b"])

        assert result == ["record"]
        assert mock_client.retrieve.call_args[1]["ids"] == [1, "b"]
        mock_client.scroll.assert_not_called()

    @patch(
        "baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient"
    )
    async def test_retrieve_for_a_tenant_filters_on_ids_and_tenant(
        self, mock_qdrant_client
    ):
        """Verify a tenant-scoped retrieve scrolls with both conditions."""
        mock_client = AsyncMock()
        mock_client.scroll.return_value = (["record"], None)
        mock_qdrant_client.return_value = mock_client

        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        ids: list[int | str] = [1, "b"]
        result = await QdrantProvider().retrieve("docs", ids, tenant_id="acme")

        assert result == ["record"]
        mock_client.retrieve.assert_not_called()
        call_kwargs = mock_client.scroll.call_args[1]
        assert call_kwargs["collection_name"] == "docs"
        assert call_kwargs["limit"] == 2
        has_id, tenant = call_kwargs["scroll_filter"].must
        assert has_id.has_id == [1, "b"]
        assert has_id.has_id is not ids  # the caller's list is never handed over
        assert tenant.key == "tenant_id"
        assert tenant.match.value == "acme"


@pytest.mark.asyncio
class TestQdrantProviderUpsertSlices:
    """One request per slice: a whole indexing batch is too big for one body."""

    @patch(
        "baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient"
    )
    async def test_a_large_batch_goes_out_in_slices_in_order(self, mock_qdrant_client):
        mock_client = AsyncMock()
        mock_qdrant_client.return_value = mock_client

        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        points = [{"id": i, "vector": [0.1, 0.2], "payload": {}} for i in range(600)]
        await QdrantProvider().upsert("docs", points)

        sent = [call.kwargs["points"] for call in mock_client.upsert.call_args_list]
        assert [len(batch) for batch in sent] == [256, 256, 88]
        assert [p.id for batch in sent for p in batch] == list(range(600))
        assert all(
            call.kwargs["wait"] is True for call in mock_client.upsert.call_args_list
        )

    @patch(
        "baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient"
    )
    async def test_batch_size_is_the_callers_to_set(self, mock_qdrant_client):
        mock_client = AsyncMock()
        mock_qdrant_client.return_value = mock_client

        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        points = [{"id": i, "vector": [0.1, 0.2], "payload": {}} for i in range(5)]
        await QdrantProvider().upsert("docs", points, batch_size=2, wait=False)

        sent = mock_client.upsert.call_args_list
        assert [len(call.kwargs["points"]) for call in sent] == [2, 2, 1]
        assert all(call.kwargs["wait"] is False for call in sent)
