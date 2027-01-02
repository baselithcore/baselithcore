"""The provider-call plumbing every ``LLMService`` call goes through.

Split out of ``service.py`` for the module size cap: the per-process
concurrency guard and the single retry layer of the LLM stack. The guard has
two forms: :func:`in_provider_slot` for an answer that arrives whole and
:func:`stream_in_provider_slot` for one that is streamed (:func:`provider_slot` is
the bare slot, for the text stream). They are mixed
into :class:`~baselith.core.services.llm.service.LLMService`, so
``service._generate_with_retry`` and ``service._concurrency_guard`` keep their
historical names and call signatures.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from typing import TYPE_CHECKING, Any

from baselith.core.lifecycle.deterministic import get_llm_override_kwargs
from baselith.core.observability.logging import get_logger
from baselith.core.resilience import retry
from baselith.core.services.llm._deadline import await_within_deadline
from baselith.core.services.llm.errors import (
    RETRYABLE_ERRORS,
    is_retryable,
    retry_after_from_exception,
    safe_error_text,
)
from baselith.core.services.llm.exceptions import RateLimitError
from baselith.core.services.llm.interfaces import LLMProviderProtocol

if TYPE_CHECKING:
    from baselith.core.config.services import LLMConfig

logger = get_logger(__name__)

#: Failures the text path retries (defined once in ``errors``): transient by
#: nature, so the condition may not hold a moment later. Client errors (bad
#: key, unknown model, malformed request) and refusals are absent on purpose —
#: resending them buys nothing but another failed attempt and another mark
#: against the circuit breaker.
_RETRYABLE = RETRYABLE_ERRORS

__all__ = [
    "ProviderCallMixin",
    "in_provider_slot",
    "provider_slot",
    "stream_in_provider_slot",
]


def _slot(service: Any) -> contextlib.AbstractAsyncContextManager[Any]:
    """The service's guard; no cap for a stand-in that is not an ``LLMService``."""
    guard = getattr(service, "_concurrency_guard", None)
    return guard() if callable(guard) else contextlib.nullcontext()


@contextlib.asynccontextmanager
async def provider_slot(service: Any) -> AsyncGenerator[None, None]:
    """Hold one slot; the wait for it is bounded by the ambient deadline.

    For a caller that opens its stream itself. The other two are awaited inside a
    deadline helper already.
    """
    slot = _slot(service)
    await await_within_deadline(slot.__aenter__())
    try:
        yield
    finally:
        await slot.__aexit__(None, None, None)


async def in_provider_slot[T](service: Any, call: Callable[[], Awaitable[T]]) -> T:
    """Run one provider call inside the service's concurrency slot.

    ``call`` is only invoked once the slot is held. Await this *inside* the
    deadline helper: time spent queueing for a slot then counts against the
    request's wall clock, like the call itself.

    Args:
        service: The service (or fallback clone) whose cap applies.
        call: Starts the provider call.
    """
    async with _slot(service):
        return await call()


async def stream_in_provider_slot[T](
    service: Any, open_stream: Callable[[], AsyncIterator[T]]
) -> AsyncGenerator[T, None]:
    """Yield from a provider stream, holding one slot from open to close.

    An open stream occupies the provider exactly like a buffered call in
    flight. Closing this generator closes the stream under it and frees the slot.

    Args:
        service: The service (or fallback clone) whose cap applies.
        open_stream: Opens the provider stream.
    """
    async with _slot(service):
        stream = open_stream()
        try:
            async for item in stream:
                yield item
        finally:
            close = getattr(stream, "aclose", None)
            if close is not None:
                await close()


class ProviderCallMixin:
    """Concurrency cap and retry around ``self.provider.generate``.

    Relies on the host class for ``config``, ``provider`` and the lazily
    created ``_concurrency_semaphore``.
    """

    config: LLMConfig
    provider: LLMProviderProtocol
    _concurrency_semaphore: asyncio.Semaphore | None

    def _concurrency_guard(self) -> contextlib.AbstractAsyncContextManager[Any]:
        """Per-process cap on in-flight provider calls (0 = unlimited).

        A slot is held only for the provider round-trip, so retries between
        attempts do not pin a slot while backing off.
        """
        # int() coercion keeps legacy test doubles (Mock configs) harmless:
        # anything non-numeric reads as "unlimited".
        try:
            limit = int(getattr(self.config, "max_concurrent_requests", 0) or 0)
        except (TypeError, ValueError):
            limit = 0
        if limit <= 0:
            return contextlib.nullcontext()
        if self._concurrency_semaphore is None:
            self._concurrency_semaphore = asyncio.Semaphore(limit)
        return self._concurrency_semaphore

    @retry(
        max_attempts=3,
        base_delay=1.0,
        max_delay=30.0,
        retryable_exceptions=_RETRYABLE,
    )
    async def _generate_with_retry(
        self, prompt: str, model: str, json_mode: bool, **kwargs: Any
    ) -> tuple[str, int]:
        """
        Generate response with automatic retry on transient provider failures.

        This is the SINGLE retry layer of the LLM stack: providers do not
        retry on their own (a stacked provider-level retry multiplied
        attempts up to 3x3 per request and re-tried non-transient failures).
        Rate limits, 5xx, connection errors and timeouts are retried;
        everything else fails fast and feeds the provider's circuit breaker.

        Args:
            prompt: Input prompt
            model: Model to use
            json_mode: Whether to request JSON output

        Returns:
            Tuple of (content, tokens_used)

        Raises:
            RateLimitError: If rate limit exceeded (will be retried)
            LLMProviderError: For other provider errors
        """
        try:
            # Apply deterministic overrides (temperature=0 etc)
            overrides = get_llm_override_kwargs(self.config.provider)
            merged = {**kwargs, **overrides}

            # Bounded by the ambient LoopBudget's remaining wall-clock time
            # (plain await outside an orchestrated request), so one slow
            # provider call can't outlive the request deadline. The
            # concurrency guard additionally caps in-flight provider calls
            # per process when LLM_MAX_CONCURRENT_REQUESTS is set.
            return await await_within_deadline(
                in_provider_slot(
                    self,
                    lambda: self.provider.generate(
                        prompt=prompt, model=model, json_mode=json_mode, **merged
                    ),
                )
            )
        except _RETRYABLE as e:
            # Already typed by the provider's error mapping: the retry
            # decorator sees the class and decides. Only the log line is owed.
            logger.warning(
                "Transient provider failure (%s), will retry: %s",
                type(e).__name__,
                e,
            )
            raise
        except Exception as e:
            # Unmapped exception type (a provider without the neutral
            # taxonomy, or a library raising its own class): fall back to the
            # legacy substring heuristic so nothing that used to retry stops.
            if not is_retryable(e):
                raise
            # Carry the provider's own Retry-After through to the retry
            # layer: backing off for less than the window it asked for
            # re-sends into a closed door and deepens the throttle.
            retry_after = retry_after_from_exception(e)
            logger.warning(
                "Rate limit hit, will retry%s: %s",
                f" after {retry_after:.1f}s (server-requested)"
                if retry_after is not None
                else "",
                e,
            )
            raise RateLimitError(safe_error_text(e), retry_after=retry_after) from e
