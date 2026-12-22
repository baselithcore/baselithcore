"""What a vector store adds to be searchable by keyword as well.

A collection is searchable by keyword when it holds the encoding of
:mod:`baselith.core.services.vectorstore.lexical` for its points. Whether it does
is a property of the collection, not of the configuration: every write to a
collection that has the encoding keeps it up to date, so ``VECTORSTORE_HYBRID_SEARCH``
can differ between replicas, or be switched off and on, without leaving holes.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Sequence
from typing import Any, Final, NamedTuple

from baselith.core.config.vectorstore import get_vectorstore_config

#: Seconds a "no keyword index" answer is trusted before it is asked again: the
#: longest a running process takes to notice that a collection was upgraded.
LEXICAL_PROBE_TTL: Final = 30.0


class LexicalCoverage(NamedTuple):
    """How much of a collection is searchable by keyword."""

    points: int
    missing: int


class LexicalStore(ABC):
    """A vector store whose collections can carry a keyword index."""

    def __init__(self) -> None:
        # collection -> when the answer expires (``inf`` for one that has it).
        self._lexical_until: dict[str, float] = {}

    @staticmethod
    def wants_lexical(options: dict[str, Any]) -> bool:
        """Whether a collection created with ``options`` gets a keyword index.

        ``lexical=`` decides, then ``VECTORSTORE_HYBRID_SEARCH``: a collection
        only ever searched by vector (memories, cached answers) passes ``False``.
        """
        return options.get("lexical", get_vectorstore_config().hybrid_search) is True

    async def lexical_ready(self, collection_name: str) -> bool:
        """Whether the collection has a keyword index.

        Raises:
            Exception: When the store cannot be asked. The caller decides: a
                search goes on without keywords, a write fails and is retried.
        """
        until = self._lexical_until.get(collection_name, 0.0)
        if until > time.monotonic():
            return until == float("inf")
        found = await self._probe_lexical(collection_name)
        if found is None:
            return False
        self._remember_lexical(collection_name, found)
        return found

    def _remember_lexical(self, collection_name: str, ready: bool) -> None:
        self._lexical_until[collection_name] = (
            float("inf") if ready else time.monotonic() + LEXICAL_PROBE_TTL
        )

    def forget_lexical(self, collection_name: str) -> None:
        """Ask the store again next time (the collection may have been rebuilt)."""
        self._lexical_until.pop(collection_name, None)

    @abstractmethod
    async def _probe_lexical(self, collection_name: str) -> bool | None:
        """Ask the store; ``None`` when there is no such collection."""

    @abstractmethod
    async def enable_lexical(self, collection_name: str) -> None:
        """Give an existing collection an empty keyword index (idempotent).

        Points already stored are not in it until :meth:`encode_missing`.

        Raises:
            VectorStoreError: When the server is too old, or refuses.
        """

    @abstractmethod
    def encode_missing(
        self, collection_name: str, batch_size: int = 256
    ) -> AsyncIterator[int]:
        """Index the points that are not in the keyword index yet.

        Works from the stored payloads, so nothing is embedded again. Yields the
        number of points handled after each batch; safe to stop and run again.
        """

    @abstractmethod
    async def lexical_coverage(self, collection_name: str) -> LexicalCoverage:
        """Count the points of the collection, and those not indexed yet."""

    @abstractmethod
    async def lexical_search(
        self,
        collection_name: str,
        query_vector: Sequence[float],
        query_text: str,
        limit: int,
        **kwargs: Any,
    ) -> list[Any]:
        """The points that best match the words of ``query_text``, best first.

        Takes the same tenant, filter and score threshold as ``search``. A hit's
        ``score`` is its cosine similarity to ``query_vector``, as in ``search``:
        only the order tells how well the words matched.
        """


__all__ = ["LEXICAL_PROBE_TTL", "LexicalCoverage", "LexicalStore"]
