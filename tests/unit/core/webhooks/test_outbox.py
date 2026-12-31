"""The webhook transactional outbox: queueing, the relay, and the Postgres SQL.

The delivery guarantees under test are the ones the module docstring promises:
an event queued survives a failed dispatch, a stuck row is retried with
backoff then parked, and a duplicate enqueue is ignored.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from prometheus_client import REGISTRY
from pydantic import SecretStr

from baselith.core.config.webhooks import WebhookConfig
from baselith.core.webhooks.dispatcher import WebhookDispatcher
from baselith.core.webhooks.outbox import (
    InMemoryOutbox,
    OutboxEntry,
    OutboxState,
    retry_delay,
)
from baselith.core.webhooks.outbox_postgres import PostgresOutbox
from baselith.core.webhooks.relay import OutboxRelay
from baselith.core.webhooks.service import WebhookService
from baselith.core.webhooks.store import InMemoryWebhookStore
from baselith.core.webhooks.types import WebhookEndpoint


def _config(**kw: Any) -> WebhookConfig:
    base: dict[str, Any] = {
        "WEBHOOKS_ENABLED": True,
        "WEBHOOK_OUTBOX_ENABLED": True,
        "WEBHOOK_ALLOW_INTERNAL": True,
        "WEBHOOK_RETRY_BACKOFF_SECONDS": 0,
        "WEBHOOK_MAX_ATTEMPTS": 1,
    }
    base.update(kw)
    return WebhookConfig(**base)


async def _service(handler: Any, **kw: Any) -> tuple[WebhookService, InMemoryOutbox]:
    cfg = _config(**kw)
    store = InMemoryWebhookStore()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = WebhookService(
        store=store, config=cfg, dispatcher=WebhookDispatcher(store, cfg, client)
    )
    await store.add_endpoint(
        WebhookEndpoint(url="https://hooks.test/in", secret=SecretStr("whsec"))
    )
    outbox = InMemoryOutbox()
    service._outbox = outbox
    return service, outbox


def _ok(_: httpx.Request) -> httpx.Response:
    return httpx.Response(200)


def _relay(service: WebhookService, outbox: InMemoryOutbox, **kw: Any) -> OutboxRelay:
    return OutboxRelay(service, outbox, backoff_seconds=0.0, **kw)


class TestPublish:
    async def test_queues_instead_of_delivering(self) -> None:
        sent: list[httpx.Request] = []

        def handler(req: httpx.Request) -> httpx.Response:
            sent.append(req)
            return httpx.Response(200)

        service, outbox = await _service(handler)
        event_id = await service.publish("agent.completed", {"x": 1})
        assert event_id is not None
        assert await outbox.count() == 1
        assert sent == []  # nothing left the process yet

    async def test_without_the_outbox_it_is_a_plain_emit(self) -> None:
        sent: list[httpx.Request] = []

        def handler(req: httpx.Request) -> httpx.Response:
            sent.append(req)
            return httpx.Response(200)

        service, outbox = await _service(handler, WEBHOOK_OUTBOX_ENABLED=False)
        assert await service.publish("agent.completed", {}) is None
        assert len(sent) == 1
        assert await outbox.count() == 0

    async def test_disabled_webhooks_queue_nothing(self) -> None:
        service, outbox = await _service(_ok, WEBHOOKS_ENABLED=False)
        assert await service.publish("agent.completed", {}) is None
        assert await outbox.count() == 0

    async def test_duplicate_enqueue_is_ignored(self) -> None:
        outbox = InMemoryOutbox()
        entry = OutboxEntry(id="evt_1", event_type="a.b")
        await outbox.enqueue(entry)
        await outbox.enqueue(entry)
        assert await outbox.count() == 1


class TestRelay:
    async def test_delivers_with_the_stable_event_id_then_deletes(self) -> None:
        bodies: list[dict[str, Any]] = []

        def handler(req: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(req.content))
            return httpx.Response(200)

        service, outbox = await _service(handler)
        event_id = await service.publish("agent.completed", {"n": 7})
        assert await _relay(service, outbox).drain_once() == 1
        assert bodies[0]["id"] == event_id
        assert bodies[0]["data"] == {"n": 7}
        assert await outbox.count() == 0

    async def test_a_failing_store_reschedules_the_row(self) -> None:
        service, outbox = await _service(_ok)
        await service.publish("agent.completed", {})
        with patch.object(
            service._store, "endpoints_for_event", AsyncMock(side_effect=OSError("db"))
        ):
            await _relay(service, outbox).drain_once()
        assert await outbox.count() == 1
        row = next(iter(outbox._rows.values()))
        assert row.last_error and "db" in row.last_error
        # retried and delivered once the store is back
        assert await _relay(service, outbox).drain_once() == 1
        assert await outbox.count() == 0

    async def test_exhausted_attempts_park_the_row_as_dead(self) -> None:
        service, outbox = await _service(_ok)
        await service.publish("agent.completed", {})
        relay = _relay(service, outbox, max_attempts=2)
        with patch.object(
            service._store, "endpoints_for_event", AsyncMock(side_effect=OSError("db"))
        ):
            for _ in range(3):
                await relay.drain_once()
        assert await outbox.count(OutboxState.DEAD) == 1
        assert await outbox.count() == 0
        assert await relay.drain_once() == 0  # a dead row is never claimed again

    async def test_a_leased_row_is_not_claimed_twice(self) -> None:
        outbox = InMemoryOutbox()
        await outbox.enqueue(OutboxEntry(id="evt_1", event_type="a.b"))
        assert len(await outbox.claim(10, lease_seconds=60)) == 1
        assert await outbox.claim(10, lease_seconds=60) == []

    async def test_an_endpoint_failure_does_not_keep_the_row(self) -> None:
        # Per-endpoint retries and dead-lettering are the dispatcher's job; the
        # row only guarantees the event was dispatched.
        service, outbox = await _service(lambda _: httpx.Response(500))
        await service.publish("agent.completed", {})
        await _relay(service, outbox).drain_once()
        assert await outbox.count() == 0
        failed = await service.store.list_deliveries("default")
        assert [d.status.value for d in failed] == ["failed"]


class TestRetryDelay:
    def test_doubles_and_is_capped(self) -> None:
        assert retry_delay(1, 2.0) == 2.0
        assert retry_delay(3, 2.0) == 8.0
        assert retry_delay(50, 2.0) == 300.0

    def test_zero_base_never_waits(self) -> None:
        assert retry_delay(5, 0.0) == 0.0


class TestPostgresOutbox:
    async def test_enqueue_inside_the_callers_transaction_uses_its_cursor(
        self,
    ) -> None:
        cur = MagicMock()
        cur.execute = AsyncMock()
        with patch("baselith.core.webhooks.outbox_postgres.get_async_cursor") as own:
            await PostgresOutbox().enqueue(
                OutboxEntry(id="evt_1", event_type="a.b", data={"k": 1}), cur
            )
        own.assert_not_called()  # no second connection, no separate commit
        sql, params = cur.execute.await_args.args
        assert "INSERT INTO webhook_outbox" in sql
        assert "ON CONFLICT (id) DO NOTHING" in sql
        assert params[0] == "evt_1" and json.loads(params[3]) == {"k": 1}

    async def test_claim_is_skip_locked_on_the_database_clock(self) -> None:
        cur = MagicMock()
        cur.execute = AsyncMock()
        cur.fetchall = AsyncMock(return_value=[])
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=cur)
        ctx.__aexit__ = AsyncMock(return_value=False)
        with patch(
            "baselith.core.webhooks.outbox_postgres.get_async_cursor",
            return_value=ctx,
        ):
            assert await PostgresOutbox().claim(5, 90.0) == []
        sql, params = cur.execute.await_args.args
        assert "FOR UPDATE SKIP LOCKED" in sql
        assert "clock_timestamp()" in sql
        assert params == (5, 90.0)


def _rows(state: str) -> float | None:
    return REGISTRY.get_sample_value("baselith_webhook_outbox_rows", {"state": state})


class TestDepthGauge:
    """The backlog is visible to an alert, not only to someone querying the table."""

    async def test_publishes_the_rows_in_each_state(self) -> None:
        service, outbox = await _service(_ok)
        await service.publish("agent.completed", {"x": 1})
        await service.publish("agent.completed", {"x": 2})
        buried = await service.publish("agent.completed", {"x": 3})
        await outbox.bury(str(buried), "gave up")

        await _relay(service, outbox).publish_depth()

        assert _rows("pending") == 2
        assert _rows("dead") == 1

    async def test_counts_at_most_once_per_interval(self) -> None:
        service, outbox = await _service(_ok)
        relay = _relay(service, outbox, depth_interval_seconds=3600.0)
        await relay.publish_depth()

        await service.publish("agent.completed", {"x": 1})
        await relay.publish_depth()

        assert _rows("pending") == 0

    async def test_a_store_that_cannot_count_is_logged_not_raised(self) -> None:
        service, outbox = await _service(_ok)
        outbox.count = AsyncMock(side_effect=RuntimeError("database down"))

        await _relay(service, outbox).publish_depth()

    async def test_the_running_relay_publishes_the_backlog(self) -> None:
        service, outbox = await _service(_ok)
        buried = await service.publish("agent.completed", {"x": 1})
        await outbox.bury(str(buried), "gave up")
        relay = _relay(service, outbox, poll_seconds=0.01, depth_interval_seconds=0.0)

        await relay.start()
        await asyncio.sleep(0.05)
        await relay.stop()

        assert _rows("dead") == 1


class TestRelayDatabaseFootprint:
    """A batch must not take one connection per row, per endpoint, per lookup."""

    async def test_one_subscriber_lookup_per_event_type_in_a_batch(self) -> None:
        service, outbox = await _service(_ok)
        for _ in range(12):
            await service.publish("a.b", {}, tenant_id="default")
        store = service._store
        real, calls = store.endpoints_for_event, []

        async def counted(tenant_id: str, event_type: str) -> Any:
            calls.append((tenant_id, event_type))
            return await real(tenant_id, event_type)

        store.endpoints_for_event = counted  # type: ignore[method-assign]
        assert await _relay(service, outbox).drain_once() == 12
        assert calls == [("default", "a.b")]
        assert await outbox.count() == 0

    async def test_a_failed_lookup_reschedules_every_row_that_asked(self) -> None:
        service, outbox = await _service(_ok)
        for _ in range(3):
            await service.publish("a.b", {}, tenant_id="default")

        async def down(tenant_id: str, event_type: str) -> Any:
            raise ConnectionError("database unreachable")

        service._store.endpoints_for_event = down  # type: ignore[method-assign]
        assert await _relay(service, outbox).drain_once() == 3
        assert await outbox.count() == 3  # nothing delivered, nothing dropped

    async def test_records_and_settlements_take_a_bounded_number_of_slots(
        self,
    ) -> None:
        from baselith.core.webhooks import dispatcher as dispatcher_module
        from baselith.core.webhooks import relay as relay_module

        service, outbox = await _service(_ok)
        for _ in range(40):
            await service.publish("a.b", {}, tenant_id="default")
        live = {"record": 0, "settle": 0}
        peak = {"record": 0, "settle": 0}

        def tracked(kind: str, call: Any) -> Any:
            async def run(*args: Any, **kwargs: Any) -> Any:
                live[kind] += 1
                peak[kind] = max(peak[kind], live[kind])
                try:
                    await asyncio.sleep(0)  # let every other row reach this point
                    await asyncio.sleep(0)
                    return await call(*args, **kwargs)
                finally:
                    live[kind] -= 1

            return run

        store = service._store
        store.record_delivery = tracked("record", store.record_delivery)  # type: ignore[method-assign]
        outbox.complete = tracked("settle", outbox.complete)  # type: ignore[method-assign]
        assert await _relay(service, outbox).drain_once() == 40
        assert 1 <= peak["record"] <= dispatcher_module._RECORD_SLOTS
        assert 1 <= peak["settle"] <= relay_module._SETTLE_SLOTS
        assert await outbox.count() == 0


class TestTimeTestsCanUseAnIndex:
    """A comparison against a volatile clock read scans the whole table."""

    def test_no_where_clause_compares_against_clock_timestamp(self) -> None:
        from baselith.core.services.user_memory import store_postgres as memories
        from baselith.core.webhooks import outbox_postgres as queue

        due = queue._CLAIM.split("UPDATE webhook_outbox", 1)[0]
        for where in (due, queue._PURGE_DEAD, memories._PURGE):
            assert "clock_timestamp()" not in where
            assert "EXTRACT(EPOCH FROM now())::float8" in where
        # What is written is still the wall clock of the statement.
        assert "clock_timestamp()" in queue._CLAIM.split("UPDATE webhook_outbox", 1)[1]
