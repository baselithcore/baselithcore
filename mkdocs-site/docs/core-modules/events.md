---
title: Event System
description: Internal event bus for pub/sub communication
---

The `baselith/core/events` module provides an **event bus** for asynchronous and decoupled communication between system components.

## What is the Pub/Sub Pattern

The **Publish-Subscribe** (Pub/Sub) pattern is an asynchronous messaging paradigm where:

- **Publisher**: Emits events without knowing who will receive them
- **Subscriber**: Registers to receive specific event types
- **Event Bus**: Manages distribution of events to interested subscribers

This approach eliminates direct coupling between components, allowing for a more modular and maintainable architecture.

### Decoupling Benefits

**Modularity**: Components don't need to know each other - a plugin can emit events without knowing who listens to them.

**Extensibility**: New subscribers can be added without modifying existing publishers.

**Observability**: Centralizes logging, monitoring, and auditing by listening to system events.

**Resilience**: If a subscriber fails, it doesn't impact the publisher or other subscribers.

### When to Use Events vs Direct Calls

| Scenario                | Recommended Solution | Rationale                                  |
| ----------------------- | -------------------- | ------------------------------------------ |
| Broadcast notifications | **Events**           | A component must inform multiple listeners |
| Audit logging           | **Events**           | Track operations without coupling logic    |
| Modular pipelines       | **Events**           | Allow extensions without modifying core    |
| Request-Response        | **Direct Call**      | Immediate and specific response required   |
| Critical operations     | **Direct Call**      | Deterministic error handling required      |
| Performance critical    | **Direct Call**      | Minimal latency required                   |

!!! tip "Best Practice"
    Use events for **notifications** and **side-effects**, direct calls for **business logic** where a response is required.

---

## Structure

```text
baselith/core/events/
├── __init__.py
├── _singleton.py     # get_event_bus() / reset_event_bus() global accessor
├── bus.py            # EventBus
├── durable.py        # DurableEventBridge (stream <-> local bus)
├── listener.py       # EventListener (aggregated metrics)
├── names.py          # EventNames constants
├── routed.py         # RoutedEventBridge (two processes, one stream per direction)
├── stream.py         # EventStream protocol, InMemoryEventStream
├── stream_redis.py   # RedisEventStream
├── types.py          # Event, EventStats, handler type aliases
└── validation.py     # EventSchemaRegistry, DeadLetterQueue
```

---

## Event Bus

Asynchronous Pub/Sub:

```python
from baselith.core.events import get_event_bus, EventNames

bus = get_event_bus()

# Subscribe — decorator form; higher priority runs first (default 0)
@bus.on(EventNames.FLOW_COMPLETED, priority=10)
async def on_flow_complete(data: dict):
    print(f"Flow {data['intent']} completed in {data['duration_ms']}ms")

# Subscribe — functional form; returns an unsubscribe callable
unsubscribe = bus.subscribe(EventNames.FLOW_COMPLETED, on_flow_complete)
unsubscribe()

# Emit — returns the number of handlers invoked
await bus.emit(
    EventNames.FLOW_COMPLETED,
    {"intent": "weather", "duration_ms": 150, "success": True},
    source="orchestrator",       # optional; stored on the Event record
    correlation_id="req-42",     # optional; for tracing related events
)
```

Handlers may be `async` or plain functions (sync handlers run in the default
executor). Wildcard subscriptions — `"agent.*"`, `"*.failed"`, `"*"` — work
while `EVENT_ENABLE_WILDCARDS` is on.

### Delivery semantics

`emit()` resolves the matching handlers, appends the `Event` to the history
ring-buffer, and then runs **every handler concurrently** with
`asyncio.gather(..., return_exceptions=True)`. There is no internal queue:

- With the default `wait=True`, the `await` returns once all handlers have
  finished — or been cancelled by `EVENT_HANDLER_TIMEOUT`. A handler that
  raises is logged (and captured in the DLQ when enabled) but never
  propagates to the emitter or to the other handlers.
- With `wait=False`, each handler coroutine is wrapped in a tracked
  background task and `emit()` returns immediately.

`emit_sync(name, data, **kwargs)` is the escape hatch for non-async code:
inside a running loop it schedules `emit()` as a tracked task and returns `0`.
From a thread that has no loop of its own (an `asyncio.to_thread` worker, sync
persistence code) it marshals `emit()` onto the **application's loop** — the
one the bus saw its first `emit()` on — with `run_coroutine_threadsafe`, and
waits for the handlers unless `wait=False`. Handlers are written for that
loop: they hold loop-bound resources such as async Redis pools, and running
them on a throwaway `asyncio.run()` loop that is torn down the moment `emit()`
returns left those resources bound to a closed loop. Only a process that has
never run a loop at all falls back to `asyncio.run(emit(...))`. The
orchestrator emits `FLOW_COMPLETED` this way.

### History, dead-letter queue and schemas

- **History** — `bus.get_history(event_name=None, limit=10)` returns the most
  recent `Event` records (`name`, `data`, `timestamp`, `source`,
  `correlation_id`) from a ring-buffer sized by `EVENT_MAX_HISTORY`;
  `bus.stats` exposes `events_published`, `events_handled`,
  `handlers_registered` and `errors`.
- **Dead-letter queue** — with `EVENT_ENABLE_DLQ=true` a handler that raises
  or times out is captured as a `DeadLetterEntry` (`event_name`, `data`,
  `error`, `handler_name`, `timestamp`, `retry_count`) in a
  `DeadLetterQueue` bounded by `EVENT_DLQ_MAX_SIZE`. Reach it via
  `bus.dead_letter_queue` or the process-wide `get_dead_letter_queue()`;
  inspect with `get_all()` / `get_by_event(name)` / `stats()`, drain with
  `pop()` / `clear()`. There is no built-in retry — replaying an entry is
  the caller's decision.
- **Schemas** — `EventSchemaRegistry` (`get_schema_registry()`, attached as
  `bus.schema_registry` when `EVENT_ENABLE_VALIDATION=true`) maps event names
  to Pydantic models: `register(event_name, schema)`,
  `validate(event_name, data) -> (is_valid, error)`, `has_schema`,
  `get_schema`, `registered_events`. When the registry is attached, `emit()`
  validates every payload that has a registered schema and raises
  `EventValidationError` (no handler runs) on a mismatch; events without a
  schema pass through untouched.

---

## Practical Scenarios

Here are some concrete use cases where events improve architecture.

### Automatic Audit Trail

Automatically track all important operations without modifying business logic:

```python
from baselith.core.events import get_event_bus, EventNames

bus = get_event_bus()

# Subscriber for audit
@bus.on(EventNames.FLOW_COMPLETED)
async def audit_logger(data: dict):
    await db.insert_audit_log(
        action="flow_completed",
        intent=data["intent"],
        duration_ms=data["duration_ms"],
        timestamp=datetime.utcnow()
    )

# Subscribe to the concrete failure events (there is no generic ERROR event)
@bus.on(EventNames.AGENT_FAILED)
@bus.on(EventNames.TASK_FAILED)
@bus.on(EventNames.EVALUATION_FAILED)
async def audit_error(data: dict):
    await db.insert_audit_log(
        action="error",
        source=data.get("source"),
        error=data.get("error"),
        severity="high"
    )
```

**Benefit**: Audit logging is completely separated from business logic. You can enable/disable it without touching handler code.

### Metrics and Monitoring

Collect real-time metrics by listening to system events:

```python
from baselith.core.events import get_event_bus
import prometheus_client as prom

bus = get_event_bus()

# Prometheus Metrics
flow_duration = prom.Histogram('flow_duration_seconds', 'Flow execution time')
flow_counter = prom.Counter('flows_total', 'Total flows', ['intent', 'status'])

@bus.on(EventNames.FLOW_COMPLETED)
async def record_metrics(data: dict):
    flow_duration.observe(data['duration_ms'] / 1000)
    status = 'success' if data['success'] else 'failure'
    flow_counter.labels(intent=data['intent'], status=status).inc()
```

### Plugin Communication

Plugins can communicate with each other without knowing each other:

```python
# Plugin A: Research Plugin
await bus.emit("research.completed", {
    "query": query,
    "results": research_data,
    "confidence": 0.92
})

# Plugin B: Report Generator (auto-trigger)
@bus.on("research.completed")
async def auto_generate_report(data):
    if data["confidence"] > 0.9:
        await generate_report(data["results"])
```

**Benefit**: The Research plugin doesn't know about the Report Generator, maintaining decoupling.

---

## Standard Events

| Event                  | Emitter           | Data                         |
| ---------------------- | ----------------- | ---------------------------- |
| `FLOW_STARTED`         | Orchestrator      | intent, query                |
| `FLOW_COMPLETED`       | Orchestrator      | intent, query, response (the guarded text the user received), context, duration_ms, success, run_id, tenant_id, cost_usd, tokens, guardrails (when a guard acted), streamed (streamed answers) — on failure: intent, duration_ms, success=False, error, run_id |
| `EVALUATION_COMPLETED` | EvaluationService | score, quality, feedback     |
| `EVALUATION_DEGRADED`  | EvaluationService (the elected worker under the fleet monitor) | intent, source, state, window_mean, reference_mean, floor, samples, reason, scope (`fleet` / `worker`); also delivered as the `evaluation.degraded` webhook |
| `EVALUATION_RECOVERED` | EvaluationService (the elected worker under the fleet monitor) | intent, source, state, window_mean, reference_mean, floor, samples, reason=`recovered`, scope; also the `evaluation.recovered` webhook |
| `EXPERIENCE_RECORDED`  | ContinuousLearner | action, reward               |
| `PLUGIN_LOADED`        | PluginRegistry    | name, action                 |
| `AGENT_FAILED`         | Agent runtime     | error, source, context       |
| `TASK_FAILED`          | Task runtime      | error, source, context       |
| `EVALUATION_FAILED`    | EvaluationService | error, source, context       |
| `plugin.activated`     | HotReloadController | plugin, state, op, ok      |
| `plugin.deactivated`   | HotReloadController | plugin, state, op, ok      |
| `plugin.reloaded`      | HotReloadController | plugin, state, op, ok      |
| `plugin.failed`        | HotReloadController | plugin, state, op, ok      |

The four `plugin.*` lifecycle topics are emitted by `baselith.core.plugins.hotreload.HotReloadController`
whenever `enable_plugin`/`disable_plugin`/`reload_plugin` completes (see
[Plugins → Lifecycle events](plugins.md#lifecycle-events)) — best-effort,
fire-and-forget, never blocking or failing the lifecycle operation itself.

---

## Event Listener

Collects aggregated metrics automatically:

```python
from baselith.core.events import get_event_listener

listener = get_event_listener()

# Aggregated metrics
metrics = listener.get_metrics()
print(metrics["flows"]["total"])
print(metrics["flows"]["success_rate"])
print(metrics["flows"]["avg_duration_ms"])
```

---

## Custom Events

```python
from baselith.core.events import get_event_bus

bus = get_event_bus()

# Define custom event
MY_EVENT = "my_plugin.task_completed"

# Subscribe
@bus.on(MY_EVENT)
async def handle_my_event(data):
    await process_completion(data)

# Emit from plugin
await bus.emit(MY_EVENT, {"task_id": "123", "result": "success"})
```

---

## Context Propagation

The EventBus automatically preserves **Context Variables** (via `contextvars`) across asynchronous boundaries.

When an event is emitted, the current `tenant_id` **and** the emitting `user_id`
from the calling context are captured. Both are restored within the handler's
execution environment (for `async` and `sync` handlers alike).

A `sync` handler runs in a worker thread, in a copy of the caller's context. So
its spans stay in the trace of the emitter and its log lines carry the same
`run_id`, as those of an `async` handler do. What a handler sets in its own
context ends with it.

This ensures that:

- Database queries inside handlers automatically target the correct tenant.
- Plugins declaring `tenancy: personal` resolve the **same per-user tenant** inside the handler that the emitter saw, even though the handler may run detached (see [Per-plugin tenancy](../advanced/multi-tenancy.md#per-plugin-tenancy-personal-vs-shared)).
- Security policies and rate limits are applied correctly within the background execution.
- Observability logs maintain the correct correlation.

The plugin is the exception: it is the subscriber's, not the emitter's. A handler
subscribed by a plugin, while it initialises or in one of its routes, runs as that
plugin whoever emits the event, so its [`permissions:`](../plugins/packaging.md#permissions)
and its LLM policy apply.

!!! note "Multi-Tenancy"
    If an event is emitted outside of a tenant context, it defaults to the `default` tenant context within handlers. If no user is bound, the user context is simply left unset in the handler (per-user resolution then falls back to the tenant).

---

## Performance Considerations

Events introduce a small overhead compared to direct calls. Understanding implications is important.

### Latency

**Event Dispatch**: ~0.1-0.5ms per event with few subscribers

**Direct Call**: ~0.01-0.05ms

!!! warning "Hot Path"
    Avoid events in critical code paths where every millisecond counts (e.g., real-time rendering). Prefer direct calls.

### Memory

Every registered subscriber consumes memory. With many listeners:

```python
# ❌ Don't do this
for i in range(10000):
    @bus.on("my_event")
    async def handler():
        pass  # 10k identical handlers!

# ✅ Use one handler with parametric logic
@bus.on("my_event")
async def single_handler(data):
    for processor in processors:
        await processor.handle(data)
```

### Backpressure

There is no queue to absorb slow subscribers. With the default `wait=True`
the emitter itself waits for the slowest handler (bounded only by
`EVENT_HANDLER_TIMEOUT`):

```python
from baselith.core.events import get_event_bus

bus = get_event_bus()

# Slow subscriber
@bus.on("heavy_task")
async def slow_processor(data):
    await asyncio.sleep(5)  # Heavy processing

# Every emit blocks for ~5s — the hot path pays for the handler
for i in range(1000):
    await bus.emit("heavy_task", {"id": i})
```

`wait=False` detaches the handlers into background tasks so the emitter no
longer blocks — but a burst then fans out into an unbounded number of
concurrent tasks. **Solution**: keep handlers short and hand heavy work to the
task queue:

```python
from baselith.core.task_queue import enqueue_task

@bus.on("heavy_task")
async def enqueue_heavy_task(data):
    # enqueue_task(func, *args, queue="default", **kwargs) -> job id (sync call)
    enqueue_task(process_heavy_task, data["id"])
```

### Best Practices

!!! tip "Fast Event Handler"
    Handlers should be **fast** (<10ms). For long operations, use the task queue.

!!! tip "Avoid Blocking Side-Effects"
    Do not perform blocking I/O in handlers. Always use `async/await`.

!!! tip "Subscriber Limit"
    If you have >50 subscribers for the same event, consider refactoring architecture.

---

## Durable events (crash-safe, cross-replica)

The bus delivers to the handlers registered **in this process, right now**.
Two consequences a multi-replica deployment cannot live with:

- a handler scheduled with `wait=False` is an `asyncio` task, so a worker
  killed mid-flight takes the event with it, leaving no record it existed;
- two pods each have their own bus, so an event emitted on one is invisible to
  a handler that only runs on the other.

`baselith/core/events/stream.py` adds an ordered, replayable log in front of the bus.
Consumers read through a **consumer group**: each record goes to exactly one
member and stays *pending* until that member acknowledges it. A consumer that
dies leaves its records pending rather than consumed, and `reclaim()` hands
them to a live member.

| Component | Role |
|-----------|------|
| `EventStream` | Protocol: `append` / `ensure_group` / `read` / `ack` / `reclaim` |
| `InMemoryEventStream` | Full consumer-group semantics in-process — the reference implementation, for development and tests |
| `RedisEventStream` | Redis Streams backend (`stream_redis.py`): `XADD`, `XREADGROUP`, `XACK`, `XAUTOCLAIM` |
| `DurableEventBridge` | Publishes to the log *and* the local bus, and replays the log onto this process's bus (`durable.py`) |

!!! note "Library API — not wired by default"
    The framework's own emissions go to the in-process bus only; nothing in the
    default app constructs an `EventStream` or a `DurableEventBridge`. Build and
    start the bridge yourself, as below, and publish through it.

```python
from baselith.core.events import DurableEventBridge, get_event_bus
from baselith.core.events.stream_redis import RedisEventStream

bridge = DurableEventBridge(
    RedisEventStream(redis_client),
    bus=get_event_bus(),
    group="projections",
)
await bridge.start()                                   # background consumer
await bridge.publish("order.paid", {"order_id": 7})    # logged, then emitted
...
await bridge.stop()
```

The append happens **before** the local emit: an event emitted and lost before
it reached the log is exactly the failure this removes. Consumption never feeds
back into the log — the bridge emits on the bus rather than republishing — so a
handler is free to `publish()` a *derived* event, which is recorded like any
other.

Every replica of one deployment shares a group; that is what makes each record
handled once rather than once per replica. A new group starts at the end of the
log (`XGROUP CREATE ... $`), so a replica coming up does not replay history.
The emitting tenant travels with the record and is restored before handlers
run, because a replica has no request context of its own.

!!! warning "At-least-once, not exactly-once"
    A record is acknowledged **after** its handlers run, so a process that dies
    in between will see it again. Handlers must be idempotent. For tool calls
    that is what
    [`baselith.core.orchestration.idempotency`](orchestration.md#cross-process-tool-idempotency-idempotencypy)
    provides. A record that keeps failing is dropped after
    `POISON_DELIVERY_THRESHOLD` (5) deliveries rather than blocking the reclaim
    path forever. `RedisEventStream.reclaim()` reads each record's real
    delivery count with one `XPENDING` per reclaimed batch, so the threshold
    fires on Redis too (it falls back to `2` if that lookup fails).

An `ack` that fails after the handlers ran is counted in `failed` and does not
abandon the rest of the batch. The bridge remembers up to 1,024 such record
ids; when one comes back through `reclaim()`, it is acknowledged without
running the handlers again and counted in `stats.extra["duplicates_skipped"]`.
That memory lives in the process, so a restart in between still redelivers.

`DurableEventBridge(..., accept=predicate)` checks every record before it is
emitted: one the predicate refuses, or one on which it raises, is acknowledged,
never emitted, and counted in `stats.extra["rejected"]`. The checks run in a
fixed order, each acknowledging the record without emitting it:

1. **the poison threshold**: a record delivered more than
   `POISON_DELIVERY_THRESHOLD` times is dropped without being looked at again,
   so a record that kills the consumer (or one on which the predicate raises)
   ends in a drop instead of a crash loop;
2. **a record the stream marked `oversized`** (see below), counted in
   `rejected`;
3. **the `accept` predicate**;
4. **a record already handled here** whose ack failed (`duplicates_skipped`).

`RedisEventStream(client, max_field_bytes=n)` bounds what a reader decodes from
a stream someone else writes. An entry with a raw field name or value longer
than `n` bytes (measured on the reply as the client returns it, before any
decoding), or with more than 32 fields, is never decoded or JSON-parsed: `read`
and `reclaim` return it as a `StreamRecord` with `oversized=True` and an empty
event, which the bridge acknowledges and counts in `rejected`. The default,
`None`, decodes every entry as before; `InMemoryEventStream` never sets the
flag. The whole reply still reaches the client, so bound the size of one
argument on the Redis server too (`proto-max-bulk-len`). The rejection log line
carries the event name truncated to 80 characters and `repr`'d, at warning
level only on the 1st, 2nd, 4th, 8th... rejection and at debug otherwise, so a
writer sending forged names cannot flood or forge the log. On success the bridge records
`stats.extra["last_record_id"]` and `stats.extra["last_consumed_at"]` (epoch
seconds); a failure sets `stats.extra["last_error"]` to the exception's class
name.

**A lost consumer group is re-created.** A Redis that restarts without its data
comes back with no groups, and every `XREADGROUP` and `XAUTOCLAIM` then answers
`NOGROUP`. `RedisEventStream` raises that reply (and only a reply whose error
code is `NOGROUP`) as `StreamGroupMissingError` from
`baselith/core/events/stream.py` (still a redis-py `ResponseError`). The bridge
answers it by calling `ensure_group()` again, counts each re-creation in
`stats.extra["group_recreated"]`, and retries on the next iteration; a
re-creation that fails is retried the same way, and the first failure of an
outage is logged at warning with its exception class (later ones at debug). The
loss itself is logged at warning once per outage (until a read succeeds again),
not once per retry, so an outage logs at most two warnings: the loss, and the
first failed re-creation. Any other failed iteration is logged the same way, at
warning on the first iteration of an outage and at debug after that, with
`failed` and `last_error` still counting every one. After a failed iteration
the consumer waits `block_ms`, capped at 5 s and never under 0.1 s, so
`block_ms=0` cannot spin on a dead backend. The group restarts at the end
of the stream, like any new group, so records appended between the loss and the
re-creation are not delivered. `bridge.consume_failing` is `True` from a failed
read, reclaim or ack until the next successful read. `InMemoryEventStream`
offers `drop_group(group)` to exercise this path without Redis.

Both stream classes also offer `group_info(group)`, a diagnostic outside the
`EventStream` protocol: `{"length", "pending", "lag", "last_delivered_id"}`
(`lag` is `None` for an unknown group, or on Redis before 7.0).
`RedisEventStream.trim()` runs `XTRIM MAXLEN ~ maxlen`. The delivery-count
lookup in `reclaim()` is scoped to the reclaiming consumer, so entries other
members still hold in the same id range cannot crowd its own out.

---

## Routed bridge between two processes

`DurableEventBridge` puts every replica of **one** deployment on one shared
log. Some systems are instead split into two processes that trust each other
unequally (one exposed, one holding the data), and each must send and receive
only the events their contract names. Sharing one stream between them would let
either side write anything the other then handles. `RoutedEventBridge` joins
the two buses through **two streams, one per direction**:

| Side | `outbound` | `inbound` | `publish_topics` | `accept_topics` |
|------|------------|-----------|------------------|-----------------|
| A | stream A→B | stream B→A | what A sends | what A takes from B |
| B | stream B→A | stream A→B | what B sends | what B takes from A |

Each stream has a single writer, so write access can be granted per direction.
The two lists on one side must be disjoint, or an event would loop: the
constructor raises `ValueError`.

```python
from baselith.core.events import RoutedEventBridge, register_routed_bridge
from baselith.core.events.stream_redis import RedisEventStream

bridge = RoutedEventBridge(
    name="worker",
    outbound=RedisEventStream(redis_client, key="jobs:worker->scheduler"),
    inbound=RedisEventStream(redis_client, key="jobs:scheduler->worker"),
    publish_topics={"job.finished"},
    accept_topics={"job.requested"},
    group="worker",
    peer_group="scheduler",
)
await bridge.start()
register_routed_bridge(bridge)        # get_routed_bridge("worker") finds it
```

`start()` creates this side's group on `inbound` **and** the peer's group on
`outbound`. Groups start at the end of the log, so without the second one every
event sent before the peer first started would be skipped. That is the only
time this side creates the peer's group. Appending never needs a group, so
forwarding keeps working while the peer's group is missing; if the store loses
it later, the peer's own consumer re-creates it (see the durable bridge above).
No periodic re-creation runs on the writing side, so records written while
the peer's group is missing and the peer is down are skipped when the peer
re-creates it. A `start()` that
fails partway unsubscribes its forwarders and ends its writer before re-raising,
so a retry forwards each event once; a `start()` called while another is still
starting returns at once.

**The accept list is the trust boundary.** A stream carries no sender
authentication: whoever can write `inbound` can write any event name. A record
whose name is not in `accept_topics`, or whose JSON-encoded `data` is larger
than `max_record_bytes` (64 KiB by default), is acknowledged, never emitted,
and counted in `rejected`. Keep `accept_topics` to the names the peer has a
reason to send. The JSON size check re-encodes a record that was already
decoded, so a reader facing an untrusted writer should also give its inbound
`RedisEventStream` a `max_field_bytes` (the same value as `max_record_bytes` is
a sound choice): an oversized entry is then refused before it is decoded.

**The peer does not choose the tenant.** Every record names the tenant it was
written under, and by default inbound handlers run under that tenant. With
`RoutedEventBridge(..., inbound_tenant="t")` every inbound record runs under
`"t"` instead and the record's own tenant is ignored (overridden, not
rejected), so a peer that can write the stream cannot pick the tenant its events
run under. Use it when the peer is less trusted than this side; `None` (the
default) keeps the record's tenant.

**Forwarding never blocks `emit`.** One bus handler per publish topic only
enqueues the event, with the tenant current at `emit` time, on a bounded queue
(`queue_size`, 1,000 by default) and returns. A single writer task appends,
each append bounded by `append_timeout` (2 s). A full queue drops its oldest
entry and counts it in `dropped`; a failed append keeps the entry at the head,
records `last_forward_error`, turns `healthy` false and retries after 1 s. A
failed inbound read, reclaim or ack (a lost group included) also turns `healthy`
false, until the next read succeeds.
`stop()` unsubscribes the forwarders but keeps the queue, so entries not yet
sent go out after the next `start()`. Call `stop()` after `start()` has
returned: stopping while a `start()` is still in flight is not supported. The
forwarder carries the event's name, `data` and the tenant; the `source` and
`correlation_id` given to `emit` are not forwarded, so the peer sees them as
empty.

Status pages look a bridge up with `get_routed_bridge(name)`. Registering
before `start()` (the order to prefer) makes a bridge whose start is still in
progress, or failed, visible as `running: false` / `healthy: false` rather
than absent; registering after `start()` returns, as in the example above,
leaves it unregistered until then.

The reading side trims: after every 256 inbound records it calls the inbound
stream's `trim()` when the stream has one, so the writer never needs the right
to delete from the stream.

!!! warning "At-least-once, and lossy under pressure"
    Each direction inherits the durable bridge's at-least-once delivery, so a
    handler on either side must tolerate a repeat. The outbound queue lives in
    memory: what it holds is lost if the process dies, and the oldest entries
    are dropped when it is full. A consumer that needs every event must be able
    to recover the state from its source, not only from the bridge.

`status()` is synchronous and does no I/O. It returns exactly these keys:

| Key | Meaning |
|-----|---------|
| `name`, `running`, `healthy` | Identity; started; started, the last append did not fail, and inbound consumption is not failing (`running and not append_failing and not consume_failing`) |
| `publish_topics`, `accept_topics` | The two lists, sorted |
| `forwarded`, `dropped`, `queued` | Appends that succeeded; entries dropped from a full queue; entries waiting |
| `last_forwarded_id`, `last_forward_error` | Id of the last append; class name of the last append failure (`None` once one succeeds) |
| `consumed`, `acknowledged`, `failed`, `reclaimed` | Inbound counters of the underlying `DurableEventBridge` |
| `rejected`, `duplicates_skipped` | Inbound records refused by the accept list, the size check or the stream's `max_field_bytes`; redeliveries skipped after a failed ack |
| `last_consumed_id`, `last_consumed_at`, `last_consume_error` | Last emitted record, when (epoch seconds or `None`), and the last inbound error's class name (`StreamGroupMissingError`, or `RedisGroupMissingError` on Redis, for a lost group; it stays set after recovery) |

`await bridge.stream_status()` returns `{"outbound": ..., "inbound": ...}`, each
the stream's `group_info()`: `outbound` for the peer's group, `inbound` for this
side's. A failure, or a call slower than `append_timeout`, becomes
`{"error": "<ExceptionName>"}`; a stream without `group_info` reports
`{"error": "unsupported"}`.

`bridge.oldest_queued_age()` is the seconds the head of the outbound queue has
waited (`0.0` when it is empty), measured from the event's own timestamp. A
queue that drains reports a small number; one whose append keeps failing reports
a growing one, which `queued` alone does not (a bounded queue sits at its cap
while it drops). `registered_routed_bridges()` returns a snapshot of every
registered bridge.

Registered bridges are exported to Prometheus, read when `/metrics` is scraped
and with no I/O (the numbers come from `status()` and `oldest_queued_age()`):

| Series | Meaning |
| --- | --- |
| `baselith_event_bridge_queued{bridge}` | Events in the outbound queue, not yet appended |
| `baselith_event_bridge_oldest_queued_age_seconds{bridge}` | Age of the head of that queue; `0` when empty |
| `baselith_event_bridge_healthy{bridge}` | `1` while `healthy`, `0` otherwise (also before `start()`) |

`bridge` is the name the bridge was registered under, chosen by the deployment.
A process with no registered bridge exports none of these. They are not served
under `PROMETHEUS_MULTIPROC_DIR` — see
[Observability](observability-module.md#runtime-state-gauges).

---

## Configuration

```env title=".env"
# Maximum events retained in history ring-buffer
EVENT_MAX_HISTORY=100

# Enable wildcard subscriptions (e.g. "agent.*")
EVENT_ENABLE_WILDCARDS=true

# Enable schema validation on emitted events
EVENT_ENABLE_VALIDATION=false

# Enable dead-letter queue for failed handlers
EVENT_ENABLE_DLQ=false

# Dead-letter queue capacity (oldest entries are dropped beyond it)
EVENT_DLQ_MAX_SIZE=1000

# Max seconds a single handler may run before it is cancelled (default 30)
EVENT_HANDLER_TIMEOUT=30.0
```

The values above are the defaults from `baselith/core/config/events.py`
(`EventsConfig`); `.env.example` ships none of the `EVENT_*` keys, so an
untouched deployment runs with exactly these settings.

**Important Parameters**:

- `EVENT_MAX_HISTORY`: Ring-buffer size for event history. Prevents unbounded memory growth.
- `EVENT_ENABLE_VALIDATION`: Attaches an `EventSchemaRegistry` to the bus; `emit()` then rejects payloads that fail a registered schema with `EventValidationError`.
- `EVENT_ENABLE_DLQ`: When enabled, failed or timed-out handlers are forwarded to the dead-letter queue for inspection; `EVENT_DLQ_MAX_SIZE` caps it.
- `EVENT_HANDLER_TIMEOUT`: Hard deadline per handler. Any handler that does not complete within this window is cancelled and its error is recorded (and sent to the DLQ if enabled). Increase for handlers that perform legitimate long I/O; keep it low for latency-sensitive flows.

!!! warning "Handler timeout"
    The default is **30 seconds**. Handlers that call external services without their own timeout will still be cancelled after this deadline. Design handlers to be fast (<100ms) — delegate heavy work to the task queue.
