"""The queue and workflow cases of ``benchmarks/run.py`` (async, in-memory).

The task queue behind ``baselith.core.task_queue`` is RQ on Redis and has no
in-memory backend, so "enqueue then dequeue" is measured on the two in-memory
queues the core does ship with a pluggable backend: the durable **event stream**
(append -> read -> ack, the consumer-group contract) and the webhook **outbox**
(enqueue -> claim -> complete). The workflow cases run a graph of no-op TOOL
nodes, so what is timed is the executor's per-step overhead - traversal, the
tool gate, and (durable) the checkpoint write - not the work in the node.

Each case is a coroutine function doing ``units`` operations; :func:`sync_case`
turns it into the plain callable ``run.py`` times, on one event loop that stays
open across calls so loop creation is not in the number.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

#: Operations (queue) or nodes (workflow) one call of a case performs.
QUEUE_BATCH = 100
WORKFLOW_NODES = 20


def sync_case(coro_fn: Callable[[], Awaitable[Any]]) -> Callable[[], Any]:
    """Wrap ``coro_fn`` so each call runs it to completion on a shared loop."""
    loop = asyncio.new_event_loop()

    def call() -> Any:
        return loop.run_until_complete(coro_fn())

    return call


def event_stream_case() -> tuple[Callable[[], Awaitable[None]], int]:
    """``append -> read -> ack`` on the in-memory event stream.

    The log is filled to its retention first, because a read scans the retained
    records: the number that matters is the steady state of a stream that has
    been running, not the first thousand events of an empty one.
    """
    from baselith.core.events.stream import DEFAULT_STREAM_MAXLEN, InMemoryEventStream
    from baselith.core.events.types import Event

    stream = InMemoryEventStream()
    event = Event(name="bench.event", data={"k": "v"})
    ready = False

    async def run() -> None:
        nonlocal ready
        if not ready:
            for _ in range(DEFAULT_STREAM_MAXLEN):
                await stream.append(event)
            await stream.ensure_group("bench")
            ready = True
        for _ in range(QUEUE_BATCH):
            await stream.append(event)
            records = await stream.read("bench", "c1", count=1, block_ms=0)
            await stream.ack("bench", *(r.id for r in records))

    return run, QUEUE_BATCH


def outbox_case() -> tuple[Callable[[], Awaitable[None]], int]:
    """``enqueue -> claim -> complete`` on the in-memory webhook outbox."""
    from baselith.core.webhooks.outbox import InMemoryOutbox, OutboxEntry

    outbox = InMemoryOutbox()
    counter = 0

    async def run() -> None:
        nonlocal counter
        for _ in range(QUEUE_BATCH):
            counter += 1
            await outbox.enqueue(
                OutboxEntry(id=f"e{counter}", event_type="bench", data={"k": "v"})
            )
            claimed = await outbox.claim(1, lease_seconds=30.0)
            await outbox.complete(claimed[0].id)

    return run, QUEUE_BATCH


def _workflow() -> Any:
    from baselith.core.workflows.builder import WorkflowBuilder

    builder = WorkflowBuilder("bench-noop").start()
    for i in range(WORKFLOW_NODES):
        builder = builder.tool(f"n{i}", tool_id="noop")
    return builder.end().build()


def _executor() -> Any:
    from baselith.core.workflows.executor import WorkflowExecutor

    async def noop(value: Any) -> Any:
        return value

    return WorkflowExecutor(tools={"noop": noop})


def workflow_case(*, durable: bool) -> tuple[Callable[[], Awaitable[None]], int]:
    """A run of ``WORKFLOW_NODES`` no-op TOOL nodes, with or without a checkpoint."""
    from baselith.core.workflows.executor import ExecutionStatus

    workflow, executor = _workflow(), _executor()
    runs = 0

    async def run() -> None:
        nonlocal runs
        runs += 1
        checkpoint = None
        if durable:
            from baselith.core.orchestration.checkpoint import (
                Checkpoint,
                CheckpointManager,
            )
            from baselith.core.orchestration.checkpoint_memory import (
                InMemoryCheckpointStore,
            )

            store = InMemoryCheckpointStore()
            record = Checkpoint(run_id=f"bench-{runs}", query="q")
            await store.save(record)
            checkpoint = CheckpointManager(store, record)
        result = await executor.execute(workflow, "x", checkpoint=checkpoint)
        if result.status != ExecutionStatus.COMPLETED:
            raise RuntimeError(f"workflow did not complete: {result.status}")

    return run, WORKFLOW_NODES
