"""Shared Server-Sent Events plumbing for the HTTP streaming routes.

``POST /chat/stream`` and ``GET /runs/{run_id}/events`` both hold a response
open while they wait on something slow (a model, a tool, a reviewer). A stream
that says nothing for a minute is dropped by the first proxy or client idle
timeout on the path, and the drop is indistinguishable from a crash. This
module supplies the two pieces both routes need:

* :data:`KEEPALIVE_FRAME` — an SSE comment, which every conformant consumer
  (``EventSource``, both SDKs) ignores but which is traffic on the wire;
* :class:`HeartbeatSource` — waits for the next item of an async iterator in
  slices of the heartbeat interval **without cancelling it**, so a quiet
  period yields :data:`HEARTBEAT` (send a keepalive) instead of either
  blocking or abandoning the in-flight read. One reader task serves the whole
  stream.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
from collections.abc import AsyncIterator
from typing import Any, Final

from fastapi import HTTPException

from baselith.core.config import get_app_config
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

#: An SSE comment frame: ignored by every consumer, but keeps the socket warm.
KEEPALIVE_FRAME: Final = ": keepalive\n\n"

#: Fallback when the app config predates ``SSE_HEARTBEAT_SECONDS`` (legacy
#: test doubles stub the config with a partial namespace).
DEFAULT_HEARTBEAT_SECONDS: Final = 15.0


#: Names the durable run behind a chat answer, so the user who started it can
#: stop it or attach to it (``/agent/runs/{run_id}``).
RUN_ID_HEADER: Final = "X-Baselith-Run-Id"


def run_id_header(run_id: object) -> dict[str, str]:
    """The header naming ``run_id``; empty when nobody could address the run."""
    from baselith.core.config.orchestration import get_orchestration_config

    if not isinstance(run_id, str) or not get_orchestration_config().checkpoint_enabled:
        return {}
    return {RUN_ID_HEADER: run_id}


def still_running(run_id: str) -> HTTPException:
    """The 409 of a retry whose first attempt still executes; names its run."""
    return HTTPException(
        status_code=409,
        detail="This request is still being processed; retry later.",
        headers=run_id_header(run_id),
    )


class _Heartbeat:
    """Sentinel type: the wait timed out with nothing to send."""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "HEARTBEAT"


#: Returned by :meth:`HeartbeatSource.next` when the interval elapsed quietly.
HEARTBEAT: Final = _Heartbeat()


def heartbeat_seconds() -> float:
    """The configured silence budget (``SSE_HEARTBEAT_SECONDS``)."""
    value = getattr(get_app_config(), "sse_heartbeat_seconds", None)
    try:
        seconds = float(value) if value is not None else DEFAULT_HEARTBEAT_SECONDS
    except (TypeError, ValueError):
        return DEFAULT_HEARTBEAT_SECONDS
    return seconds if seconds > 0 else DEFAULT_HEARTBEAT_SECONDS


#: What the pump puts on the queue: an item, the end of the source, a failure.
_ITEM, _DONE, _FAILED = 0, 1, 2


class HeartbeatSource:
    """Pull items from ``source``, surfacing quiet periods as :data:`HEARTBEAT`.

    One reader task per stream pumps ``source`` into a one-slot queue, and
    :meth:`next` waits on the queue for at most the heartbeat interval. The
    pump is **never** cancelled by a quiet period, so no item is lost and the
    upstream generator is not interrupted mid-step because the stream was quiet
    (a task per read, as this used to do, cost ~37 µs of scheduling per chunk).
    The one-slot queue is the back-pressure: the source runs at most one item
    ahead of the consumer plus the one the pump is holding, and what was read
    ahead is dropped on close. :meth:`aclose` cancels the pump and then closes
    the source — in that order, since closing an async generator while another
    task is inside it raises.

    Every step of the source (and the final close) runs in **one** context
    copied at construction, so a context variable the source sets on one step
    (the request's ``LoopBudget``, the plugin attribution) is still set on the
    next, and resetting its token in the source's ``finally`` does not raise.
    """

    def __init__(self, source: AsyncIterator[Any], interval: float) -> None:
        self._iterator = source.__aiter__()
        self._interval = interval
        self._queue: asyncio.Queue[tuple[int, Any]] = asyncio.Queue(maxsize=1)
        self._reader: asyncio.Task[None] | None = None
        self._ended = False
        self._context = contextvars.copy_context()

    async def _pump(self) -> None:
        """Move the source's items to the queue, then its end or its failure."""
        put = self._queue.put
        step = self._iterator.__anext__
        try:
            while True:
                await put((_ITEM, await step()))
        except StopAsyncIteration:
            await put((_DONE, None))
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            await put((_FAILED, exc))

    async def next(self, timeout: float | None = None) -> Any:
        """Return the next item, or :data:`HEARTBEAT` after a quiet interval.

        Args:
            timeout: An upper bound tighter than the interval (e.g. a wall-clock
                deadline); the wait never exceeds ``min(interval, timeout)``.

        Raises:
            StopAsyncIteration: The source is exhausted.
            Exception: Whatever the source raised (once; then the stream is over).
        """
        if self._ended:
            raise StopAsyncIteration
        if self._reader is None:
            self._reader = asyncio.get_running_loop().create_task(
                self._pump(), context=self._context
            )
        queue = self._queue
        if queue.empty():
            wait = self._interval if timeout is None else min(self._interval, timeout)
            try:
                async with asyncio.timeout(max(wait, 0.0)):
                    kind, payload = await queue.get()
            except TimeoutError:
                return HEARTBEAT
        else:
            kind, payload = queue.get_nowait()
        if kind == _ITEM:
            return payload
        self._ended = True
        if kind == _DONE:
            raise StopAsyncIteration
        raise payload

    async def aclose(self) -> None:
        """Cancel the reader, then close the source (never raises)."""
        reader, self._reader = self._reader, None
        if reader is not None:
            if not reader.done():
                reader.cancel()
                # ``wait`` never raises the task's own outcome, but does let a
                # cancellation of *this* task through.
                await asyncio.wait({reader})
            if not reader.cancelled():
                # Mark the outcome retrieved: no "exception never retrieved".
                with contextlib.suppress(BaseException):
                    reader.exception()
        aclose = getattr(self._iterator, "aclose", None)
        if aclose is not None:
            try:
                # Same context as the reads: the source's ``finally`` resets
                # the tokens it set there.
                await asyncio.get_running_loop().create_task(
                    aclose(), context=self._context
                )
            except Exception:
                logger.debug("sse_source_close_failed", exc_info=True)


__all__ = [
    "DEFAULT_HEARTBEAT_SECONDS",
    "HEARTBEAT",
    "KEEPALIVE_FRAME",
    "RUN_ID_HEADER",
    "HeartbeatSource",
    "heartbeat_seconds",
    "run_id_header",
    "still_running",
]
