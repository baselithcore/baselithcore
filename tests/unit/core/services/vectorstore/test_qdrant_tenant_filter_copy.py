"""A caller's Qdrant ``Filter`` is never edited by the tenant-isolation merge.

The merge used to append the ``tenant_id`` condition to the caller's own
``Filter``. A filter reused across pages of a scroll, across calls or across
the retry decorator then collected one more tenant condition every time.
"""

from unittest.mock import AsyncMock, patch

import pytest
from qdrant_client.models import FieldCondition, Filter, MatchValue

from baselith.core.services.vectorstore.providers._qdrant_queries import (
    merge_tenant_filter,
    scope_filter_to_tenant,
)


def _cond(key: str, value: str) -> FieldCondition:
    return FieldCondition(key=key, match=MatchValue(value=value))


def _tenants(flt: Filter) -> list[FieldCondition]:
    must = flt.must if isinstance(flt.must, list) else [flt.must]
    return [c for c in must if getattr(c, "key", None) == "tenant_id"]


class TestScopeFilterToTenant:
    def test_keeps_the_callers_conditions_and_adds_the_tenant(self) -> None:
        mine = Filter(must=[_cond("kind", "doc")], should=[_cond("lang", "it")])

        scoped = scope_filter_to_tenant(mine, "acme")

        assert [c.key for c in scoped.must] == ["kind", "tenant_id"]
        assert scoped.should == mine.should

    def test_does_not_edit_the_filter_it_was_given(self) -> None:
        mine = Filter(must=[_cond("kind", "doc")])

        scope_filter_to_tenant(mine, "acme")

        assert [c.key for c in mine.must] == ["kind"]

    def test_the_same_filter_scoped_twice_carries_one_tenant_condition(self) -> None:
        mine = Filter(must=[_cond("kind", "doc")])

        scope_filter_to_tenant(mine, "acme")
        again = scope_filter_to_tenant(mine, "acme")

        assert len(_tenants(again)) == 1

    @pytest.mark.parametrize(
        ("must", "expected_keys"),
        [
            (None, ["tenant_id"]),
            ([], ["tenant_id"]),
            (_cond("kind", "doc"), ["kind", "tenant_id"]),
        ],
    )
    def test_handles_a_missing_empty_or_single_must(
        self, must: object, expected_keys: list[str]
    ) -> None:
        mine = Filter(must=must)  # type: ignore[arg-type]

        scoped = scope_filter_to_tenant(mine, "acme")

        assert [c.key for c in scoped.must] == expected_keys

    @pytest.mark.parametrize("candidate", [None, {"kind": "doc"}])
    def test_anything_that_is_not_a_filter_becomes_a_tenant_only_filter(
        self, candidate: object
    ) -> None:
        scoped = scope_filter_to_tenant(candidate, "acme")

        assert [c.key for c in scoped.must] == ["tenant_id"]


class TestMergeTenantFilter:
    def test_installs_the_scoped_copy_and_leaves_the_callers_filter_alone(self) -> None:
        mine = Filter(must=[_cond("kind", "doc")])

        merged = merge_tenant_filter({"tenant_id": "acme", "filter": mine})

        assert len(merged["query_filter"].must) == 2
        assert len(mine.must) == 1
        assert "tenant_id" not in merged

    def test_without_a_tenant_the_filter_is_passed_through(self) -> None:
        mine = Filter(must=[_cond("kind", "doc")])

        merged = merge_tenant_filter({"query_filter": mine})

        assert merged["query_filter"] is mine


@pytest.mark.asyncio
@patch("baselith.core.services.vectorstore.providers.qdrant_provider.AsyncQdrantClient")
class TestProviderReusingAFilter:
    async def test_scroll_pages_with_one_filter_stay_at_one_tenant_condition(
        self, mock_qdrant_client: AsyncMock
    ) -> None:
        client = AsyncMock()
        client.scroll.return_value = ([], None)
        mock_qdrant_client.return_value = client
        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        provider = QdrantProvider()
        mine = Filter(must=[_cond("kind", "doc")])
        for _ in range(3):
            await provider.scroll("docs", scroll_filter=mine, tenant_id="acme")

        sent = [c[1]["scroll_filter"] for c in client.scroll.call_args_list]
        assert [len(_tenants(f)) for f in sent] == [1, 1, 1]
        assert [len(f.must) for f in sent] == [2, 2, 2]
        assert len(mine.must) == 1

    async def test_search_calls_with_one_filter_stay_at_one_tenant_condition(
        self, mock_qdrant_client: AsyncMock
    ) -> None:
        client = AsyncMock()
        client.query_points.return_value.points = []
        mock_qdrant_client.return_value = client
        from baselith.core.services.vectorstore.providers.qdrant_provider import (
            QdrantProvider,
        )

        provider = QdrantProvider()
        mine = Filter(must=[_cond("kind", "doc")])
        for _ in range(3):
            await provider.search(
                "docs", [0.1, 0.2], query_filter=mine, tenant_id="acme"
            )

        sent = [c[1]["query_filter"] for c in client.query_points.call_args_list]
        assert [len(_tenants(f)) for f in sent] == [1, 1, 1]
        assert len(mine.must) == 1
