"""Group-commit writer for the durable audit sink.

One commit per event is the expensive way to be durable: each commit costs an
``fsync`` (two, with the checkpoint file) and holds the write lock. This writer
keeps the guarantee and shares the cost. Callers enqueue an event and wait; a
single writer drains the queue, commits **every event that is waiting** (up to
``batch_size``) in one transaction, and only then releases the callers whose
events were in it.

**What "acknowledged" means.** :meth:`GroupCommitWriter.submit` returns after the
transaction holding the event has committed and the checkpoint has been
published, exactly the point at which the one-event-per-transaction sink
returned. An acknowledged event is durable; one that was queued when the process
died was never acknowledged. Batching changes how many events share a commit,
never what a caller is told.

**Order.** Events are committed in the order they were submitted (one FIFO queue,
one writer), so the chain's order is the submission order.

**One bad event cannot fail its neighbours.** A batch that fails to commit rolls
back whole; its events are then retried one by one, so only the event that is
actually bad raises, in its own caller.

**Single writer, no idle thread.** The writer is a task on a one-thread
executor, started by the first event of a burst and gone when the queue is
empty. :meth:`close` drains what is queued, so a shutdown loses nothing it had
accepted.

**Back-pressure.** The queue is bounded. When it is full, ``submit`` waits for
room on an executor thread (never on the event loop), so a stalled disk slows
the callers that produce events instead of growing memory without bound or
silently dropping evidence.
"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, InvalidStateError, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = ["GroupCommitWriter"]


@dataclass(slots=True)
class _Pending:
    payload: dict[str, Any]
    done: Future[None]


def _settle(item: _Pending, error: BaseException | None) -> None:
    """Resolve an event's future; a future already resolved is left as it is."""
    try:
        if error is None:
            item.done.set_result(None)
        else:
            item.done.set_exception(error)
    except InvalidStateError:
        pass


class GroupCommitWriter:
    """Commit audit events in groups, one writer, bounded queue.

    Args:
        commit_batch: Writes the payloads in one transaction, in order; raises
            if the transaction does not commit (nothing is then stored).
        commit_one: Writes a single payload in its own transaction; used to
            retry a failed batch event by event.
        batch_size: Most events per transaction.
        linger_s: How long to wait for a batch to fill; ``0`` commits whatever
            is queued at once.
        queue_size: Bound on events waiting for the writer.
    """

    def __init__(
        self,
        commit_batch: Callable[[Sequence[dict[str, Any]]], None],
        commit_one: Callable[[dict[str, Any]], None],
        *,
        batch_size: int = 64,
        linger_s: float = 0.0,
        queue_size: int = 10_000,
    ) -> None:
        self._commit_batch = commit_batch
        self._commit_one = commit_one
        self._batch_size = max(1, batch_size)
        self._linger_s = max(0.0, linger_s)
        self._queue: queue.Queue[_Pending] = queue.Queue(maxsize=max(1, queue_size))
        self._guard = threading.Lock()
        self._draining = False
        self._closed = False
        self._executor: ThreadPoolExecutor | None = None
        #: Batches committed and events in them; read by tests and metrics.
        self.batches = 0
        self.events = 0

    # ------------------------------------------------------------ producers

    async def submit(self, payload: dict[str, Any]) -> None:
        """Queue ``payload`` and wait until the batch holding it has committed.

        Raises:
            RuntimeError: The writer is closed.
            Exception: The error that kept this event from being stored.
        """
        pending = _Pending(payload, Future())
        if self._closed:
            raise RuntimeError("the audit sink is closed")
        try:
            self._queue.put_nowait(pending)
        except queue.Full:
            # Back-pressure: wait for room off the event loop.
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, self._queue.put, pending)
        self._kick()
        # Shielded: a caller that is cancelled while it waits has still handed
        # the event over, and it is committed regardless; the cancellation must
        # not reach the writer's future.
        await asyncio.shield(asyncio.wrap_future(pending.done))

    def _kick(self) -> None:
        """Start the writer unless one is already draining."""
        with self._guard:
            closed = self._closed
            if not closed:
                if self._draining:
                    return
                self._draining = True
                if self._executor is None:
                    self._executor = ThreadPoolExecutor(
                        max_workers=1, thread_name_prefix="audit-writer"
                    )
                executor = self._executor
        if closed:
            # Raced a ``close``: the event was never accepted.
            self._fail_all(RuntimeError("the audit sink is closed"))
            return
        try:
            executor.submit(self._drain)
        except RuntimeError as exc:  # executor shut down under us
            with self._guard:
                self._draining = False
            self._fail_all(exc)

    # --------------------------------------------------------------- writer

    def _take_batch(self) -> list[_Pending]:
        """Up to ``batch_size`` queued events, waiting up to the linger for more."""
        batch: list[_Pending] = []
        deadline = time.monotonic() + self._linger_s
        while len(batch) < self._batch_size:
            try:
                batch.append(self._queue.get_nowait())
                continue
            except queue.Empty:
                pass
            remaining = deadline - time.monotonic()
            if not batch or remaining <= 0:
                break
            try:
                batch.append(self._queue.get(timeout=remaining))
            except queue.Empty:
                break
        return batch

    def _drain(self) -> None:
        """Commit batches until the queue is empty, then stop being the writer."""
        try:
            while True:
                batch = self._take_batch()
                if not batch:
                    with self._guard:
                        if self._queue.empty():
                            self._draining = False
                            return
                    continue
                self._commit(batch)
        except BaseException as exc:  # never leave callers waiting on a dead writer
            with self._guard:
                self._draining = False
            self._fail_all(exc)
            raise

    def _commit(self, batch: list[_Pending]) -> None:
        try:
            self._commit_batch([item.payload for item in batch])
        except Exception as exc:
            if len(batch) == 1:
                _settle(batch[0], exc)
                return
            logger.warning(
                "audit_batch_failed_retrying_singly",
                extra={"events": len(batch), "error": str(exc)},
            )
            for item in batch:
                self._commit_single(item)
            return
        self.batches += 1
        self.events += len(batch)
        for item in batch:
            _settle(item, None)

    def _commit_single(self, item: _Pending) -> None:
        try:
            self._commit_one(item.payload)
        except Exception as exc:
            _settle(item, exc)
            return
        self.batches += 1
        self.events += 1
        _settle(item, None)

    def _fail_all(self, error: BaseException) -> None:
        """Fail every queued event: the writer cannot run."""
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                return
            _settle(item, error)

    # ------------------------------------------------------------- shutdown

    def close(self) -> None:
        """Stop accepting events, commit what is queued, and release the writer.

        Idempotent and never raises. Events submitted after this fail with
        ``RuntimeError``.
        """
        with self._guard:
            self._closed = True
            executor = self._executor
            self._executor = None
        if executor is not None:
            executor.shutdown(wait=True)
        # Anything that slipped in around the shutdown was never accepted.
        self._fail_all(RuntimeError("the audit sink is closed"))
