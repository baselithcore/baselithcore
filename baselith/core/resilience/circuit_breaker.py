"""
Service-Level Fault Tolerance and Stability.

Implements the Circuit Breaker pattern to ensure system stability
during external service degradations. Prevents cascading failures by
isolating faulty dependencies and allowing them to recover through
monitored state transitions (Closed -> Open -> Half-Open).
"""

import asyncio
import contextlib
import inspect
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from functools import wraps
from types import TracebackType
from typing import Any, Literal, TypeVar

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

T = TypeVar("T")


class CircuitState(Enum):
    """Circuit breaker states."""

    CLOSED = "closed"  # Normal operation
    OPEN = "open"  # Failing, reject requests
    HALF_OPEN = "half_open"  # Testing if service recovered


@dataclass
class CircuitStats:
    """Circuit breaker statistics.

    ``failures`` counts **consecutive** failures — it is the trip signal and is
    reset by any success. ``total_failures`` is the lifetime tally, kept for
    observability because the consecutive counter no longer carries it.
    """

    failures: int = 0
    total_failures: int = 0
    successes: int = 0
    last_failure_time: float = 0
    last_success_time: float = 0


class CircuitBreaker:
    """
    Guardian for external I/O and service dependencies.

    Monitors the success/failure rates of wrapped calls. If failures
    exceed a configurable threshold, the circuit 'trips', immediately
    rejecting subsequent calls to protect resources. Automatically
    handles state transitions based on timeouts and trial calls.
    """

    def __init__(
        self,
        name: str,
        fail_max: int | None = None,
        reset_timeout: int | None = None,
        half_open_max: int | None = None,
    ):
        """
        Initialize circuit breaker.

        Args:
            name: Name for logging
            fail_max: Failures before opening circuit
            reset_timeout: Seconds before trying half-open
            half_open_max: Max requests in half-open state
        """
        from baselith.core.config.resilience import get_resilience_config

        config = get_resilience_config()

        self.name = name
        self.fail_max = fail_max if fail_max is not None else config.cb_fail_max
        self.reset_timeout = (
            reset_timeout if reset_timeout is not None else config.cb_reset_timeout
        )
        self.half_open_max = (
            half_open_max if half_open_max is not None else config.cb_half_open_max
        )

        self._state = CircuitState.CLOSED
        self._stats = CircuitStats()
        self._half_open_attempts = 0
        # Which round of probes the slots belong to, and when the last one was
        # taken: see ``_maybe_half_open`` and ``_release_probe``.
        self._half_open_round = 0
        self._last_probe_time = 0.0
        # Single lock guards every state mutation. All critical sections are
        # synchronous (no awaits held), so the same threading.Lock is safe for
        # both sync and async call paths and gives them genuine mutual
        # exclusion — a prior two-lock design let sync and async callers race.
        self._sync_lock = threading.Lock()

    def _maybe_half_open(self) -> None:
        """Apply the OPEN -> HALF_OPEN transition once reset_timeout elapsed.

        Idempotent and caller MUST hold ``self._sync_lock``. Only the first
        caller past the timeout flips state and resets the probe counter, so
        ``half_open_max`` is honoured under concurrency instead of every
        waiting caller resetting it and stampeding the recovering service.

        A half-open circuit whose probes are all still unanswered after
        another ``reset_timeout`` (a stream whose consumer stopped reading)
        starts a new round, so no held probe can keep the circuit shut.
        """
        now = time.time()
        if self._state == CircuitState.OPEN:
            if now - self._stats.last_failure_time < self.reset_timeout:
                return
            logger.info(f"Circuit {self.name}: OPEN -> HALF_OPEN")
            self._state = CircuitState.HALF_OPEN
        elif (
            self._state != CircuitState.HALF_OPEN
            or self._half_open_attempts < self.half_open_max
            or now - self._last_probe_time < self.reset_timeout
        ):
            return
        self._half_open_attempts = 0
        self._half_open_round += 1

    @property
    def state(self) -> CircuitState:
        """Get current state, applying any pending timeout transition."""
        with self._sync_lock:
            self._maybe_half_open()
            return self._state

    def _record_success(self) -> None:
        """Record successful call.

        A success clears the consecutive-failure counter in every state. Without
        this, ``failures`` accumulated for the process's whole lifetime and a
        breaker with ``fail_max=5`` tripped after five *total* failures however
        far apart — opening on a service with a ~0% recent error rate.
        """
        with self._sync_lock:
            self._stats.successes += 1
            self._stats.last_success_time = time.time()
            self._stats.failures = 0

            if self._state == CircuitState.HALF_OPEN:
                logger.info(f"Circuit {self.name}: HALF_OPEN -> CLOSED")
                self._state = CircuitState.CLOSED

    def _record_exception(self, exc: BaseException, probe: int | None) -> None:
        """Settle a guarded call that raised *exc*.

        A failure of the dependency is any ``Exception``, or a cancellation
        that comes from the dependency's own time limit
        (:func:`~baselith.core.resilience.dependency_timeout.dependency_timeout`).
        Anything else (the caller cancelled, closed the stream or interrupted
        the process) ended the call without an answer and is not counted.

        Args:
            exc: What the call raised.
            probe: The half-open round whose slot the call holds, if any.
        """
        failed = isinstance(exc, Exception)
        if isinstance(exc, asyncio.CancelledError):
            from baselith.core.resilience.dependency_timeout import (
                dependency_timed_out,
            )

            failed = dependency_timed_out()
        if failed:
            self._record_failure(exc, probe)
        else:
            self._release_probe(probe)

    def _record_failure(self, exc: BaseException, probe: int | None = None) -> None:
        """Record failed call.

        An exception that marks itself ``breaker_neutral`` is not a failure of
        the dependency: the service answered, and the answer was "no" to this
        one request (a malformed payload, a policy refusal). Counting it would
        let one caller's bad request open the breaker for every caller — five
        rejected schemas from one page took a healthy LLM provider out for the
        whole deployment. It is not a sign of health either, so it is
        invisible to the breaker (see :meth:`_release_probe`).
        """
        if getattr(exc, "breaker_neutral", False):
            self._release_probe(probe)
            return
        with self._sync_lock:
            self._stats.failures += 1
            self._stats.total_failures += 1
            self._stats.last_failure_time = time.time()

            if self._state == CircuitState.CLOSED:
                if self._stats.failures >= self.fail_max:
                    logger.warning(f"Circuit {self.name}: CLOSED -> OPEN")
                    self._state = CircuitState.OPEN
            elif self._state == CircuitState.HALF_OPEN:
                logger.warning(f"Circuit {self.name}: HALF_OPEN -> OPEN")
                self._state = CircuitState.OPEN

    def _release_probe(self, probe: int | None) -> None:
        """A call that settled nothing: neither failure nor health.

        Either the dependency answered "no" to this one request, or the caller
        left before it answered. An answer to one request proves nothing about
        the others — a validation layer in front of a degraded backend rejects
        a malformed payload as fast as ever — and the caller chose that input.
        So it must not clear the failure streak (one caller sending bad
        requests would keep a degraded provider's breaker shut for everybody),
        nor close a half-open circuit on a probe that never reached the model.

        In HALF_OPEN the probe slot taken at admission is handed back, so a
        real call decides whether the dependency recovered. Only the call that
        took a slot in the current round returns one: a call admitted while
        the circuit was closed holds none.
        """
        if probe is None:
            return
        with self._sync_lock:
            if (
                self._state == CircuitState.HALF_OPEN
                and probe == self._half_open_round
                and self._half_open_attempts > 0
            ):
                self._half_open_attempts -= 1

    def __call__(self, func: Callable[..., T]) -> Callable[..., Any]:
        """Decorator usage — supports sync, async, and async-generator functions."""
        if inspect.isasyncgenfunction(func):
            # An async-generator function is NOT a coroutine function: calling
            # it only constructs the generator (which cannot fail), and every
            # real error surfaces during iteration. Without this branch the
            # breaker recorded an unconditional success per stream and never
            # saw in-stream failures — a silent no-op on streaming paths.
            @wraps(func)
            async def async_gen_wrapper(*args: Any, **kwargs: Any) -> Any:
                """Async-generator execution wrapper."""
                with self._sync_lock:
                    probe = self._check_state()
                try:
                    # ``aclosing``: a caller that stops early closes this
                    # wrapper, and the stream it wraps must be closed with it.
                    # Left to the garbage collector, the provider's HTTP
                    # response stayed open (and its connection out of the
                    # pool) until some later turn of the loop.
                    async with contextlib.aclosing(func(*args, **kwargs)) as stream:
                        async for item in stream:
                            yield item
                except BaseException as e:
                    self._record_exception(e, probe)
                    raise
                # Only a fully consumed stream counts as a success; one closed
                # early (GeneratorExit) only gives its probe slot back.
                self._record_success()

            return async_gen_wrapper

        if inspect.iscoroutinefunction(func):

            @wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> T:
                """Asynchronous execution wrapper."""
                return await self.async_call(func, *args, **kwargs)

            return async_wrapper

        @wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> T:
            """Synchronous execution wrapper."""
            return self.call(func, *args, **kwargs)

        return wrapper

    def _check_state(self) -> int | None:
        """Admit a call or raise. Must be called under ``_sync_lock``.

        Returns:
            The half-open round whose probe slot the call now holds, or
            ``None`` when the circuit is closed and no slot is involved.
        """
        self._maybe_half_open()
        if self._state == CircuitState.OPEN:
            raise CircuitBreakerError(f"Circuit {self.name} is OPEN")
        if self._state == CircuitState.HALF_OPEN:
            if self._half_open_attempts >= self.half_open_max:
                raise CircuitBreakerError(f"Circuit {self.name} half-open limit")
            self._half_open_attempts += 1
            self._last_probe_time = time.time()
            return self._half_open_round
        return None

    def call(self, func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Execute function with circuit breaker protection."""
        with self._sync_lock:
            probe = self._check_state()
        try:
            result = func(*args, **kwargs)
            self._record_success()
            return result
        except BaseException as e:
            self._record_exception(e, probe)
            raise

    async def async_call(
        self,
        func: Callable[..., Awaitable[T]],
        *args: Any,
        **kwargs: Any,
    ) -> T:
        """Execute async function with circuit breaker protection."""
        # Brief synchronous critical section — never held across the await below.
        with self._sync_lock:
            probe = self._check_state()
        try:
            result = await func(*args, **kwargs)
            self._record_success()
            return result
        except BaseException as e:
            self._record_exception(e, probe)
            raise

    def __enter__(self) -> "CircuitBreaker":
        """Context manager entry."""
        if self.state == CircuitState.OPEN:
            raise CircuitBreakerError(f"Circuit {self.name} is OPEN")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> Literal[False]:
        """Context manager exit."""
        if exc_type is not None:
            self._record_exception(
                exc_val if exc_val is not None else Exception("Unknown circuit error"),
                None,  # the context-manager form takes no probe slot
            )
        else:
            self._record_success()
        return False  # Don't suppress exceptions

    async def __aenter__(self) -> "CircuitBreaker":
        """Async context manager entry."""
        if self.state == CircuitState.OPEN:
            raise CircuitBreakerError(f"Circuit {self.name} is OPEN")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> Literal[False]:
        """Async context manager exit."""
        if exc_type is not None:
            self._record_exception(
                exc_val if exc_val is not None else Exception("Unknown circuit error"),
                None,  # the context-manager form takes no probe slot
            )
        else:
            self._record_success()
        return False

    def get_stats(self) -> dict[str, str | int]:
        """Get circuit breaker statistics."""
        return {
            "name": self.name,
            "state": self.state.value,
            # Consecutive failures (the trip signal) plus the lifetime tally.
            "failures": self._stats.failures,
            "total_failures": self._stats.total_failures,
            "successes": self._stats.successes,
            "fail_max": self.fail_max,
            "reset_timeout": self.reset_timeout,
        }


class CircuitBreakerError(Exception):
    """Raised when circuit breaker is open."""

    pass


@dataclass
class CircuitBreakerConfig:
    """Configuration for circuit breaker."""

    fail_max: int = 5
    reset_timeout: int = 60
    half_open_max: int = 1


# Pre-configured circuit breakers
_circuit_breakers: dict[str, CircuitBreaker] = {}
_registry_lock = threading.Lock()


def get_circuit_breaker(
    name: str,
    config: CircuitBreakerConfig | None = None,
) -> CircuitBreaker:
    """Get or create a named circuit breaker.

    Guarded by a lock: an unlocked check-then-set could create two divergent
    breaker instances for the same name under import-time concurrency.
    """
    with _registry_lock:
        if name not in _circuit_breakers:
            if config:
                _circuit_breakers[name] = CircuitBreaker(
                    name,
                    fail_max=config.fail_max,
                    reset_timeout=config.reset_timeout,
                    half_open_max=config.half_open_max,
                )
            else:
                _circuit_breakers[name] = CircuitBreaker(name)
        return _circuit_breakers[name]


def all_circuit_breaker_stats() -> dict[str, dict[str, str | int]]:
    """Stats snapshot of every registered breaker (read-only).

    Observability seam for dashboards/health surfaces: the registry itself
    stays private so callers cannot mutate or replace breakers. The snapshot
    is taken under the registry lock; per-breaker stats reads are plain
    attribute reads of monotonically updated counters.
    """
    with _registry_lock:
        breakers = dict(_circuit_breakers)
    return {name: breaker.get_stats() for name, breaker in breakers.items()}
