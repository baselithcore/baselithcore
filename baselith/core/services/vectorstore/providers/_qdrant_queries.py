"""Raw and grouped Qdrant queries with tenant-filter enforcement.

Bodies of ``QdrantProvider.query_points`` / ``query_points_groups``,
extracted for the module size cap. The tenant-isolation merge (add the
``tenant_id`` condition to a copy of any caller-supplied filter, never
replace or edit it) is shared by both; resilience decorators stay on
the provider's thin delegating methods.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchValue

from baselith.core.observability.logging import get_logger
from baselith.core.services.vectorstore.exceptions import VectorStoreError
from baselith.core.services.vectorstore.providers._qdrant_options import (
    apply_search_defaults,
)

if TYPE_CHECKING:
    from baselith.core.services.vectorstore.providers.qdrant_provider import (
        QdrantProvider,
    )

logger = get_logger(__name__)


def scope_filter_to_tenant(candidate: object, tenant_id: str) -> Filter:
    """Return *candidate* narrowed to *tenant_id*, leaving *candidate* untouched.

    The caller's own conditions are kept and the ``tenant_id`` condition is
    added to ``must``. The caller's ``Filter`` is copied, never edited: a
    filter reused across pages, calls or retries would otherwise collect one
    more tenant condition each time. Anything that is not a ``Filter``
    (``None`` included) is replaced by a tenant-only filter.
    """
    tenant = FieldCondition(key="tenant_id", match=MatchValue(value=tenant_id))
    if not isinstance(candidate, Filter):
        return Filter(must=[tenant])
    must = candidate.must
    merged: list[Any]
    if must is None:
        merged = [tenant]
    elif isinstance(must, list):
        merged = [*must, tenant]
    else:
        merged = [must, tenant]
    return candidate.model_copy(update={"must": merged})


def merge_tenant_filter(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Fold ``tenant_id`` into ``query_filter`` (isolation is never optional).

    Mutates and returns *kwargs*: pops ``tenant_id``/``filter`` aliases and
    installs the merged ``query_filter``. A ``Filter`` the caller passed in is
    not modified.
    """
    tenant_id = kwargs.pop("tenant_id", None)
    query_filter = kwargs.pop("query_filter", kwargs.pop("filter", None))

    if tenant_id:
        query_filter = scope_filter_to_tenant(query_filter, tenant_id)

    if query_filter:
        kwargs["query_filter"] = query_filter
    return kwargs


async def query_points_impl(
    provider: QdrantProvider,
    collection_name: str,
    query_vector: Sequence[float],
    limit: int,
    **kwargs: Any,
) -> Any:
    """See ``QdrantProvider.query_points``."""
    try:
        kwargs = apply_search_defaults(merge_tenant_filter(kwargs))
        return await provider.client.query_points(
            collection_name=collection_name,
            query=list(query_vector),
            limit=limit,
            **kwargs,
        )
    except Exception as e:
        logger.error(f"Raw query_points in '{collection_name}' failed: {e}")
        raise VectorStoreError(f"Query points failed: {e}") from e


async def query_points_groups_impl(
    provider: QdrantProvider,
    collection_name: str,
    query_vector: Sequence[float],
    group_by: str,
    limit: int,
    group_size: int,
    **kwargs: Any,
) -> Any:
    """See ``QdrantProvider.query_points_groups``."""
    try:
        kwargs = apply_search_defaults(merge_tenant_filter(kwargs))
        return await provider.client.query_points_groups(
            collection_name=collection_name,
            query=list(query_vector),
            group_by=group_by,
            limit=limit,
            group_size=group_size,
            **kwargs,
        )
    except Exception as e:
        logger.error(f"Grouped query in '{collection_name}' failed: {e}")
        raise VectorStoreError(f"Query points groups failed: {e}") from e


async def delete_by_filter_impl(
    provider: QdrantProvider,
    collection_name: str,
    key: str,
    value: Any,
    **kwargs: Any,
) -> None:
    """See ``QdrantProvider.delete_by_filter``.

    A ``list``/``tuple``/``set`` value means "match ANY of these values" —
    one round-trip for a whole batch instead of one delete call per value.
    """
    try:
        wait = kwargs.pop("wait", True)
        tenant_id = kwargs.pop("tenant_id", None)

        if isinstance(value, (list, tuple, set, frozenset)):
            match: Any = MatchAny(any=list(value))
        else:
            match = MatchValue(value=value)
        must_conditions: list[Any] = [FieldCondition(key=key, match=match)]

        if tenant_id:
            must_conditions.append(
                FieldCondition(key="tenant_id", match=MatchValue(value=tenant_id))
            )

        await provider.client.delete(
            collection_name=collection_name,
            points_selector=Filter(must=must_conditions),
            wait=wait,
        )
        logger.debug(f"Deleted points from '{collection_name}' where {key}={value}")
    except Exception as e:
        logger.error(
            f"Failed to delete points from '{collection_name}' with filter {key}={value}: {e}"
        )
        raise VectorStoreError(f"Delete by filter failed: {e}") from e


def is_missing_collection(exc: Exception) -> bool:
    """True when an exception signals a not-yet-created Qdrant collection.

    Qdrant answers a read against an unknown collection with HTTP 404
    (``Not found: Collection ... doesn't exist!``). That is a permanent,
    non-transient condition — retrying never helps — and semantically means
    "no data", so a read should treat it as an empty result rather than an
    error worth logging and retrying.
    """
    if getattr(exc, "status_code", None) == 404:
        return True
    text = str(exc).lower()
    return (
        "doesn't exist" in text
        or "not found: collection" in text
        # The in-process engine: ``Collection docs not found``.
        or (text.startswith("collection ") and text.endswith(" not found"))
    )


__all__ = [
    "delete_by_filter_impl",
    "is_missing_collection",
    "merge_tenant_filter",
    "query_points_groups_impl",
    "query_points_impl",
    "scope_filter_to_tenant",
]
