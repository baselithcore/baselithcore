"""Close a stream together with the generator that reads it.

An ``async for`` inside an async generator does not close what it iterates when
the generator itself is closed: the inner stream waits for the garbage
collector, with the provider connection open and its usage unreported.
"""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

__all__ = ["closing_stream"]


@asynccontextmanager
async def closing_stream[T](
    stream: AsyncIterator[T],
) -> AsyncIterator[AsyncIterator[T]]:
    """As :func:`contextlib.aclosing`, for iterators that may have no ``aclose``."""
    try:
        yield stream
    finally:
        close = getattr(stream, "aclose", None)
        closed = close() if callable(close) else None
        if inspect.isawaitable(closed):
            await closed
