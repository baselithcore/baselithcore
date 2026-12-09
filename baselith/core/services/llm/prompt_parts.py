"""A prompt string that remembers where its stable prefix ends.

A plain-text prompt reaches a provider as one string, which leaves the
provider no way to tell the part of the turn that repeats from one request to
the next (instructions, few-shot examples, older conversation) from the part
that changes (retrieved chunks, the new question). Prompt caching needs
exactly that boundary: Anthropic reads a cached prefix only up to a marked
block edge.

:class:`SegmentedPrompt` carries the boundary without changing anything else.
It *is* the string, character for character, so every layer between the caller
and the provider (cost estimation, spans, fallbacks) handles it as it always
has. A provider that knows what to do with the boundaries (Anthropic) splits
the user turn there and marks the edge; every other provider sends the text
unchanged. Any operation that builds a new string from it (concatenation,
slicing, ``replace``) returns a plain ``str``, so boundaries can never be
applied to text they no longer describe: a layer that rewrites the prompt
silently turns the cache hint off instead of misplacing it.
"""

from __future__ import annotations

from collections.abc import Iterable
from itertools import pairwise
from typing import Self

__all__ = ["SegmentedPrompt"]


class SegmentedPrompt(str):
    """A prompt whose first ``breakpoints[i]`` characters are a reusable prefix.

    Attributes:
        breakpoints: Strictly ascending character offsets, each strictly inside
            the text. The text before an offset is stable across consecutive
            requests of the same conversation; the provider may cache the
            prefix that ends there.
    """

    breakpoints: tuple[int, ...]

    def __new__(cls, text: str, breakpoints: Iterable[int] = ()) -> Self:
        """Wrap ``text``, keeping only boundaries that fall inside it.

        Args:
            text: The prompt.
            breakpoints: Offsets where a stable prefix ends. Offsets at or
                beyond either end of the text are dropped (an empty block
                cannot be sent), the rest are sorted and de-duplicated.
        """
        obj = super().__new__(cls, text)
        size = len(obj)
        obj.breakpoints = tuple(
            sorted({b for b in breakpoints if isinstance(b, int) and 0 < b < size})
        )
        return obj

    def __getnewargs__(self) -> tuple[str, tuple[int, ...]]:  # type: ignore[override]
        """Keep the boundaries through ``copy`` and ``pickle``."""
        return (str(self), self.breakpoints)

    def blocks(self) -> list[tuple[str, bool]]:
        """Split the text at its boundaries.

        Returns:
            ``(text, ends_a_stable_prefix)`` pairs, in order; their texts
            concatenate to the whole prompt. Only the last block can be a
            volatile tail, so it is the only one flagged ``False``.
        """
        edges = (0, *self.breakpoints, len(self))
        text = str(self)
        return [(text[start:end], end != len(text)) for start, end in pairwise(edges)]
