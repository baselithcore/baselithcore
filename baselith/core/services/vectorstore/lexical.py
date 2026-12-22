"""Texts as sparse keyword vectors: the lexical half of hybrid search.

An embedding finds a passage that means the same thing; it is weak on the token
that means only itself, an error code or a setting name. This module turns a
chunk into the weights BM25 gives its words, as a sparse vector a store can keep
next to the embedding:

* a document's value for a word is its saturated, length-normalised frequency;
* a query names its words, and the store weighs each one by how rare it is.

No model is involved, so any stored chunk can be encoded from its payload alone:
turning hybrid search on for an existing collection embeds nothing again.

What this module writes is stored, so the tokenizer and the constants below may
not change under :data:`LEXICAL_VECTOR`: a different encoding needs a new name.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Mapping
from functools import lru_cache
from itertools import pairwise
from typing import Any, Final, NamedTuple

from baselith.core.utils.text_canon import canonicalize

#: Name of the sparse vector (and table prefix) this encoding is stored under.
LEXICAL_VECTOR: Final = "lexical_v1"

#: Dimensions words are hashed to: the most a pgvector ``sparsevec`` may have.
DIMENSIONS: Final = 1_000_000_000

_K1: Final = 1.2
_B: Final = 0.75
#: Words of a typical chunk (800 characters). A constant instead of the
#: collection's true average, which would change every stored weight as it moved.
_TYPICAL_WORDS: Final = 128

#: Distinct words of a chunk that are kept: what a ``sparsevec`` can store.
MAX_DOCUMENT_TERMS: Final = 16_000

#: Distinct words of a question that are searched, first come first kept.
MAX_QUERY_TERMS: Final = 64

#: Characters of a question that are read, the longest the chat API accepts.
MAX_QUERY_CHARS: Final = 8_000

#: Share of the best match's strength below which a match is dropped. Merging
#: looks at ranks alone, so a chunk that shares only a question's common words
#: would otherwise count as much as the runner-up of a real match.
WEAK_MATCH: Final = 0.5

_WORD = re.compile(r"[^\W_]+")
#: Words glued by the characters identifiers use: ``ERR-4417``, ``max_idle_conn``.
#: Starts only where a word starts and never gives letters back (``++``): anything
#: else makes one endless word, a pasted key or hash, cost its length squared.
_COMPOUND = re.compile(r"(?<![^\W_])[^\W_]++(?:[-_./:][^\W_]++)+")
#: Scripts written without spaces, where a run of letters is not one word.
_UNSPACED = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]{2,}")


class SparseText(NamedTuple):
    """A text as parallel ``indices`` (ascending, 1-based) and ``values``."""

    indices: list[int]
    values: list[float]


def tokenize(text: str) -> list[str]:
    """The words of ``text``, accents and case removed.

    An identifier yields itself and its parts, so ``ERR-4417`` is found by the
    whole code, which is rare, and by ``4417``. Chinese and Japanese runs yield
    their character pairs.
    """
    canonical = canonicalize(text)
    words: list[str] = []
    for word in _WORD.findall(canonical):
        run = _UNSPACED.fullmatch(word)
        words.extend(a + b for a, b in pairwise(word)) if run else words.append(word)
    words.extend(_COMPOUND.findall(canonical))
    return words


@lru_cache(maxsize=65_536)
def _index(word: str) -> int:
    digest = hashlib.blake2b(word.encode(), digest_size=8).digest()
    return int.from_bytes(digest) % DIMENSIONS + 1


def encode_document(text: str) -> SparseText:
    """The stored vector of ``text`` (empty for a text with no words)."""
    words = tokenize(text)
    norm = _K1 * (1 - _B + _B * len(words) / _TYPICAL_WORDS)
    weights: dict[int, float] = {}
    for word, count in Counter(words).most_common(MAX_DOCUMENT_TERMS):
        weight = count * (_K1 + 1) / (count + norm)
        weights[_index(word)] = max(weight, weights.get(_index(word), 0.0))
    indices = sorted(weights)
    return SparseText(indices, [round(weights[i], 4) for i in indices])


def encode_query(text: str) -> list[int]:
    """The distinct word indices of a question, ascending."""
    words = dict.fromkeys(tokenize(text[:MAX_QUERY_CHARS]))
    return sorted({_index(word) for word in list(words)[:MAX_QUERY_TERMS]})


def lexical_text(payload: Mapping[str, Any]) -> str:
    """What is searched by keyword in a stored chunk: its names and its text."""
    parts = (payload.get(key) for key in ("title", "filename", "text"))
    return "\n".join(part for part in parts if isinstance(part, str) and part)


__all__ = [
    "DIMENSIONS",
    "LEXICAL_VECTOR",
    "MAX_DOCUMENT_TERMS",
    "MAX_QUERY_CHARS",
    "MAX_QUERY_TERMS",
    "WEAK_MATCH",
    "SparseText",
    "encode_document",
    "encode_query",
    "lexical_text",
    "tokenize",
]
