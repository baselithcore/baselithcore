"""Stand-ins for the Anthropic SDK client."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from types import SimpleNamespace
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
        message = await create(**request)

        async def get_final_message() -> Any:
            return message

        yield SimpleNamespace(get_final_message=get_final_message)

    return stream
