"""Which collections a chat request may search.

``ChatRequest.kb_label`` is chosen by the client and names a vector-store
collection. A client free to name any could read the ones that hold agent
memory or another application's documents, so it is held to the list the
knowledge API and the MCP tools already enforce.
"""

from __future__ import annotations

from baselith.core.auth.types import InsufficientPermissionsError

__all__ = ["CollectionNotExposedError", "exposed_collection"]


class CollectionNotExposedError(InsufficientPermissionsError):
    """The request names a collection that is not exposed (HTTP 403)."""


def exposed_collection(label: str | None) -> str | None:
    """Validate a client-named collection.

    Args:
        label: The collection, or ``None`` for the configured default one.

    Returns:
        The collection to search, ``None`` for the default.

    Raises:
        CollectionNotExposedError: ``label`` is neither the default collection
            nor listed in ``KNOWLEDGE_COLLECTIONS``.
    """
    if not label:
        return None
    from baselith.core.config.knowledge import get_knowledge_config

    if label in get_knowledge_config().collections:
        return label
    from baselith.core.config.vectorstore import get_vectorstore_config

    if label == get_vectorstore_config().collection_name:
        return None
    raise CollectionNotExposedError(f"Collection {label[:64]!r} is not exposed.")
