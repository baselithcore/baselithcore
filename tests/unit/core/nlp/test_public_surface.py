"""The nlp package's promised surface: what ``__all__`` lists, and nothing hidden.

A package promoted to ``beta`` promises every name in its ``__all__``, so the list
has to be what consumers really use, resolvable, and documented. The helpers the
framework and the plugins import by submodule path are re-exported from the
package; the private remote stand-ins and the convenience pipeline are not.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path

import pytest

import baselith.core.nlp as nlp

pytestmark = [pytest.mark.unit]

DOCS = (
    Path(__file__).resolve().parents[4]
    / "mkdocs-site"
    / "docs"
    / "core-modules"
    / "nlp.md"
)

#: Where each re-exported helper is defined: the package must hand out the same object.
DEFINED_IN = {
    "aencode_query": "roles",
    "cache_key": "roles",
    "model_prompt": "roles",
    "DOCUMENT": "roles",
    "QUERY": "roles",
    "score_pairs": "rerank",
    "extract_spacy_metadata": "spacy_utils",
    "is_spacy_available": "spacy_utils",
    "CachedEmbedder": "models",
    "get_embedder": "models",
    "get_reranker": "models",
    "LazyEmbedder": "lazy",
    "LazyReranker": "lazy",
    "aget_embedder": "lazy",
    "aget_reranker": "lazy",
}


def test_the_promised_names_are_exactly_these():
    assert sorted(nlp.__all__) == sorted(DEFINED_IN)
    assert len(nlp.__all__) == len(set(nlp.__all__))


@pytest.mark.parametrize("name", sorted(DEFINED_IN))
def test_each_name_is_the_object_its_module_defines(name):
    module = importlib.import_module(f"baselith.core.nlp.{DEFINED_IN[name]}")

    assert getattr(nlp, name) is getattr(module, name)


def test_the_private_remote_stand_ins_are_not_promised():
    for name in ("RemoteCrossEncoder", "RemoteEmbeddingModel", "use_remote_reranker"):
        assert name not in nlp.__all__


def test_the_convenience_pipeline_is_importable_but_not_promised():
    from baselith.core.nlp import get_pipeline

    assert callable(get_pipeline)
    assert "get_pipeline" not in nlp.__all__


@pytest.mark.parametrize("name", sorted(DEFINED_IN))
def test_every_promised_name_is_documented(name):
    text = DOCS.read_text(encoding="utf-8")

    assert re.search(rf"\b{re.escape(name)}\b", text), f"{name} is not on nlp.md"
