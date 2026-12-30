"""
Bulkhead pattern.

Limits concurrent execution of specific operations to prevent resource exhaustion.

Library primitive: nothing in the framework wraps a call in a :class:`Bulkhead`,
so no request path is concurrency-limited by default and
``RESILIENCE_BULKHEAD_MAX_CONCURRENT`` changes nothing until code of yours
builds a ``Bulkhead()`` without an explicit limit. Applying one is a decision
about a specific dependency (how many calls it can take at once), made at that
dependency's call site with its own number, which is why the framework does not
guess a default for any of them.
"""

import asyncio
import functools
import inspect
from collections.abc import Callable
from threading import Lock
from typing import Any, TypeVar

from baselith.core.config.resilience import get_resilience_config

F = TypeVar("F", bound=Callable[..., Any])


class Bulkhead:
    """
    Bulkhead pattern for limiting concurrent operations.

    Prevents resource exhaustion by limiting how many operations
    can run concurrently.

    Example:
        ```python
        api_bulkhead = Bulkhead(max_concurrent=10)

        @api_bulkhead
        async def call_api():
            return await make_request()
        ```
    """

    def __init__(self, max_concurrent: int | None = None, name: str = "default"):
        """
        Initialize bulkhead.

        Args:
            max_concurrent: Maximum concurrent operations (default:
                ``RESILIENCE_BULKHEAD_MAX_CONCURRENT``, read only here).
            name: Name of this bulkhead, used in error messages.

        Raises:
            ValueError: If the limit is below 1. A semaphore of 0 would make
                every call wait forever, which is a hang, not a limit.
        """
        config = get_resilience_config()
        self.max_concurrent = (
            max_concurrent
            if max_concurrent is not None
            else config.bulkhead_max_concurrent
        )
        if self.max_concurrent < 1:
            raise ValueError(
                f"Bulkhead '{name}': max_concurrent must be at least 1, "
                f"got {self.max_concurrent}"
            )
        self.name = name
        self._semaphore = asyncio.Semaphore(self.max_concurrent)
        self._current = 0
        self._lock = Lock()

    @property
    def available(self) -> int:
        """Get number of available slots."""
        with self._lock:
            return self.max_concurrent - self._current

    def __call__(self, func: F) -> F:
        """Decorator to wrap async function with bulkhead."""
        if not inspect.iscoroutinefunction(func):
            raise TypeError("Bulkhead decorator only works with async functions")

        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            async with self._semaphore:
                with self._lock:
                    self._current += 1
                try:
                    return await func(*args, **kwargs)
                finally:
                    with self._lock:
                        self._current -= 1

        return wrapper  # type: ignore[return-value]
