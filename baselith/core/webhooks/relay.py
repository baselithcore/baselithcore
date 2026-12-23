"""The outbox relay: dispatches queued webhook events, from any replica.

One relay runs in every API process when ``WEBHOOK_OUTBOX_ENABLED`` is on. They
do not coordinate: the store's lease (``FOR UPDATE SKIP LOCKED``) keeps two of
them off the same row, and a relay that dies mid-delivery simply lets its lease
lapse so another one picks the row up. See :mod:`baselith.core.webhooks.outbox`
for the delivery guarantees.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING

from baselith.core.observability.logging import get_logger
from baselith.core.observability.metrics import WEBHOOK_OUTBOX_ROWS
from baselith.core.webhooks.outbox import (
    OutboxEntry,
    OutboxState,
    OutboxStore,
    retry_delay,
)
from baselith.core.webhooks.types import WebhookEndpoint, WebhookEvent

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from baselith.core.webhooks.service import WebhookService

logger = get_logger(__name__)

__all__ = ["OutboxRelay"]

type _Lookup = asyncio.Future[list[WebhookEndpoint]]

#: Outbox rows the relay settles (delete, reschedule, bury) at the same time. A
#: batch finishes together when its receivers are fast, and one connection per
#: row would then queue the whole batch on the pool the API requests share.
_SETTLE_SLOTS = 4


class OutboxRelay:
    """Poll the outbox and hand each due event to the webhook service."""

    def __init__(
        self,
        service: WebhookService,
        store: OutboxStore,
        *,
        poll_seconds: float = 2.0,
        batch_size: int = 50,
        lease_seconds: float = 120.0,
        max_attempts: int = 8,
        backoff_seconds: float = 2.0,
        depth_interval_seconds: float = 30.0,
    ) -> None:
        self._service = service
        self._store = store
        self._poll = poll_seconds
        self._batch = batch_size
        self._lease = lease_seconds
        self._max_attempts = max_attempts
        self._backoff = backoff_seconds
        # A COUNT on every poll would cost more than the poll itself.
        self._depth_interval = depth_interval_seconds
        self._depth_due = 0.0
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self._settling = asyncio.Semaphore(_SETTLE_SLOTS)

    async def drain_once(self) -> int:
        """Claim one batch and dispatch it; return how many rows were handled."""
        from baselith.core.db.session_setup import system_tenant_scope

        # The relay serves every tenant: with RLS on it must say so.
        with system_tenant_scope():
            entries = await self._store.claim(self._batch, self._lease)
            if not entries:
                return 0
            # One subscriber lookup per (tenant, event type) in the batch, not
            # one per row: fifty rows of one event type asked the same question
            # fifty times, at the same moment.
            asked: dict[tuple[str, str], _Lookup] = {}
            await asyncio.gather(*(self._dispatch(entry, asked) for entry in entries))
        return len(entries)

    def _subscribers(
        self, asked: dict[tuple[str, str], _Lookup], entry: OutboxEntry
    ) -> Awaitable[list[WebhookEndpoint]]:
        key = (entry.tenant_id, entry.event_type)
        lookup = asked.get(key)
        if lookup is None:
            lookup = asked[key] = asyncio.ensure_future(
                self._service.subscribers(entry.tenant_id, entry.event_type)
            )
        return lookup

    async def _dispatch(
        self, entry: OutboxEntry, asked: dict[tuple[str, str], _Lookup]
    ) -> None:
        if entry.attempts > self._max_attempts:
            logger.error(
                "webhook_outbox_dead",
                extra={"event_id": entry.id, "attempts": entry.attempts},
            )
            async with self._settling:
                await self._store.bury(
                    entry.id, entry.last_error or "attempts exhausted before delivery"
                )
            return
        event = WebhookEvent(
            id=entry.id,
            type=entry.event_type,
            tenant_id=entry.tenant_id,
            created_at=entry.created_at,
            data=entry.data,
        )
        try:
            endpoints = await self._subscribers(asked, entry)
            await self._service.deliver_event(event, endpoints=endpoints)
        except Exception as exc:
            delay = retry_delay(entry.attempts, self._backoff)
            logger.warning(
                "webhook_outbox_retry",
                extra={
                    "event_id": entry.id,
                    "attempts": entry.attempts,
                    "retry_in": delay,
                    "error": str(exc),
                },
            )
            async with self._settling:
                await self._store.fail(entry.id, f"{type(exc).__name__}: {exc}", delay)
            return
        async with self._settling:
            await self._store.complete(entry.id)

    async def publish_depth(self) -> None:
        """Set ``baselith_webhook_outbox_rows`` from the store, when due.

        At most once per ``depth_interval_seconds``. A store that cannot count
        is logged: a missing gauge must never stop the deliveries.
        """
        from baselith.core.db.session_setup import system_tenant_scope

        now = time.monotonic()
        if now < self._depth_due:
            return
        self._depth_due = now + self._depth_interval
        try:
            # The backlog of every tenant: with RLS on the relay must say so.
            with system_tenant_scope():
                for state in OutboxState:
                    rows = await self._store.count(state)
                    WEBHOOK_OUTBOX_ROWS.labels(state=state.value).set(rows)
        except Exception as exc:
            logger.warning("webhook_outbox_depth_failed: %s", exc)

    async def run(self) -> None:
        """Drain until :meth:`stop`; a failing poll is logged, never fatal."""
        while not self._stopping.is_set():
            handled = 0
            try:
                handled = await self.drain_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("webhook_outbox_poll_failed: %s", exc)
            await self.publish_depth()
            if handled >= self._batch:
                continue  # a full batch means more is probably waiting
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), timeout=self._poll)

    async def start(self) -> None:
        """Start the background loop (idempotent)."""
        if self._task is None or self._task.done():
            self._stopping.clear()
            self._task = asyncio.create_task(self.run(), name="webhook-outbox-relay")

    async def stop(self) -> None:
        """Stop the loop; a delivery in flight finishes or its lease lapses."""
        self._stopping.set()
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
