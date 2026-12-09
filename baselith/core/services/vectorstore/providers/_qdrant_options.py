"""Opt-in Qdrant index options: scalar quantization and a query-time ``hnsw_ef``.

Both are off by default (``VECTORSTORE_QDRANT_QUANTIZATION=none``,
``VECTORSTORE_QDRANT_HNSW_EF=0``), and then nothing here adds an argument to a
call: a deployment that never sets them talks to Qdrant exactly as before.

* **Scalar quantization** stores an int8 copy of every vector in RAM (a quarter of
  the float32 footprint) and searches it, then rescoring the best candidates
  against the originals, which stay on disk. It is chosen when a collection is
  *created*; an existing collection keeps the configuration it has, and changing
  it is a deliberate ``update_collection`` call, never a side effect of boot.
* **``hnsw_ef``** is the query-time candidate list: larger buys recall for
  latency, per search, with no rebuild. ``0`` leaves Qdrant's default.
"""

from __future__ import annotations

from typing import Any

from qdrant_client.models import (
    ScalarQuantization,
    ScalarQuantizationConfig,
    ScalarType,
    SearchParams,
)

from baselith.core.config.vectorstore import get_vectorstore_config

__all__ = ["apply_search_defaults", "collection_options"]


def collection_options() -> dict[str, Any]:
    """Extra ``create_collection`` arguments for the configured quantization."""
    if get_vectorstore_config().qdrant_quantization != "scalar":
        return {}
    return {
        "quantization_config": ScalarQuantization(
            scalar=ScalarQuantizationConfig(
                type=ScalarType.INT8, quantile=0.99, always_ram=True
            )
        )
    }


def apply_search_defaults(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Add the configured ``hnsw_ef`` to a query's ``search_params``.

    A caller that passes its own ``search_params`` keeps them untouched. Mutates
    and returns ``kwargs``.
    """
    ef = int(get_vectorstore_config().qdrant_hnsw_ef)
    if ef > 0 and "search_params" not in kwargs:
        kwargs["search_params"] = SearchParams(hnsw_ef=ef)
    return kwargs
