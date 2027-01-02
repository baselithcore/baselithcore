"""Stand-ins for the Anthropic SDK client."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any


def stream_of(
    create: Callable[..., Awaitable[Any]],
) -> Callable[..., AbstractAsyncContextManager[Any]]:
    """A ``messages.stream`` that adds up to what ``create`` returns.

    The provider reads a whole reply as a stream; a test still says what the
    reply is, and reads what was sent, on one mock.
    """

    @asynccontextmanager
    async def stream(**request: Any) -> AsyncIterator[Any]:
        yield _Stream(await create(**request))

    return stream


class _Stream:
    """A stream already read by the SDK helper: no events, one message."""

    def __init__(self, message: Any) -> None:
        self._message = message

    async def __aiter__(self) -> AsyncIterator[Any]:
        for event in ():
            yield event

    async def get_final_message(self) -> Any:
        return self._message
