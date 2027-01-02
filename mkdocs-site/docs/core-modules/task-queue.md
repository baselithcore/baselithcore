---
title: Task Queue
description: Distributed queues for asynchronous jobs with Redis
---

The `baselith/core/task_queue` module manages **asynchronous jobs** via Redis Queue (RQ), allowing heavy processing without blocking HTTP responses.

## Distributed Architecture Explained

The task queue separates processing into two components:

**API Server**: Receives requests, queues jobs, responds immediately

**Workers**: Process jobs in background, independently scalable

### Sync vs Async: When to Use the Queue

| Scenario                | Approach          | Rationale                   |
| ----------------------- | ----------------- | --------------------------- |
| Immediate HTTP Response | **Sync**          | Latency <100ms acceptable   |
| Heavy processing        | **Async (Queue)** | Avoid HTTP timeouts         |
| Batch processing        | **Async (Queue)** | Don't block resources       |
| Long-running tasks      | **Async (Queue)** | >30s of processing          |
| Fan-out pattern         | **Async (Queue)** | Process N items in parallel |

**Practical Example**:

```python
from baselith.core.task_queue import enqueue_task

# ❌ WRONG: Sync processing blocks HTTP
@app.post("/documents")
async def upload_document(file: UploadFile):
    content = await process_file(file)         # 2 minutes!
    embeddings = await generate_embeddings(content)  # 1 minute!
    await index_document(embeddings)
    return {"status": "done"}                  # Timeout after 3 min

# ✅ RIGHT: Queue and run in background
@app.post("/documents")
async def upload_document(file: UploadFile):
    job_id = enqueue_task(process_document, file_path=file.filename)
    return {"job_id": job_id, "status": "queued"}  # Immediate response!
```

---

## Structure

```text
baselith/core/task_queue/
├── __init__.py     # public API: get_queue_redis_connection, get_queue,
│                   #             enqueue_task, schedule_task, CronExpression,
│                   #             get_dead_letter_queue
├── scheduler.py    # TaskScheduler, get_task_scheduler, enqueue_task, schedule_task
├── status.py       # TaskTracker, TaskStatus, TaskInfo, get_task_tracker, helpers
├── monitor.py      # WorkerMonitor, WorkerInfo, QueueInfo, get_worker_monitor
├── dead_letter.py  # DeadLetterQueue, DeadLetterRecord, get_dead_letter_queue, dead_letter_handler, job_killed_handler
├── job_death.py    # JobKilledError: how a killed job ended, and what to queue after it
├── job_loop.py     # run_in_job_loop, job_loop: the event loop a job runs its async code on
├── trace_context.py # W3C traceparent propagation across the queue boundary, and the log context of a job
├── cron.py         # CronExpression — pure-stdlib 5-field cron parser
├── metrics_endpoint.py # /metrics of a worker: what its jobs counted
├── queue_stats.py  # depth, age, workers and dead letters, read when the API is scraped
├── worker.py       # TenantAwareWorker, start_worker: the worker process
├── supervisor.py   # WorkerSupervisor: several workers under one process
└── jobs/           # Job definitions (incl. agent_run.py — async agent runs)
```

!!! note "Library API — not wired by default"
    Nothing in the default app enqueues the document and indexing jobs:
    `ingest_document_task`, `batch_ingest_task` and `reindex_collection_task`
    (`jobs/documents.py`) and `run_indexing_job` (`jobs/indexing.py`) have no
    producer in `baselith/core/` or the official plugins. Enqueue them from host or
    plugin code — for example
    `enqueue_task(run_indexing_job, incremental=True, queue="documents")` —
    and run a worker on that queue. The indexing job's `JOB_*`
    [realtime events](realtime.md#event-model-realtimeevent-eventtype) fire only when you do.
    `run_agent_task` (`jobs/agent_run.py`) *is* wired, through
    [`/agent/async`](#async-agent-runs-agentasync).

The package `__all__` is intentionally small:

```python
from baselith.core.task_queue import (
    get_queue_redis_connection,  # -> redis.Redis
    get_queue,                   # -> rq.Queue (name="default" unless given)
    enqueue_task,                # immediate enqueue (tenant-aware)
    schedule_task,               # delayed enqueue
    CronExpression,              # 5-field cron parser (see below)
    get_dead_letter_queue,       # -> DeadLetterQueue (see Dead-Letter Queue)
)
```

Importing the package imports neither `redis` nor `rq`: both are imported on
the first use of the queue (`get_queue_redis_connection()`, `get_queue()`). The
package is on the API's import path (the workflow scheduler reads
`CronExpression` from it), and an API process that never enqueues a job has no
use for either.

!!! warning "API surface"
    There is **no** `enqueue`, `TaskPriority`, `Job`, `TaskTracker`,
    `TaskScheduler`, or `WorkerMonitor` exported at the package level. The
    classes live in their submodules (`baselith.core.task_queue.scheduler`,
    `baselith.core.task_queue.status`, `baselith.core.task_queue.monitor`). Jobs are plain
    callables enqueued by reference — there is no `Job` base class. All of
    the scheduler/tracker/monitor methods are **synchronous** (RQ is sync).

---

## Enqueue Tasks

The package-level helpers enqueue plain callables. `enqueue_task` also injects
the current tenant id into the job metadata.

!!! note "Tenant & user context restoration"
    Jobs run under `TenantAwareWorker` (`baselith/core/task_queue/worker.py`), which
    rebinds `tenant_id` from the job metadata around each `perform_job`. If the
    job metadata carries a `user_id` (pass it via `meta={"user_id": …}`), the
    worker rebinds the user context too — so plugins declaring `tenancy: personal`
    resolve the right per-user tenant inside the job. See
    [Per-plugin tenancy](../advanced/multi-tenancy.md#per-plugin-tenancy-personal-vs-shared).
    A job enqueued with no `tenant_id` in its metadata (out-of-request work)
    falls back to `"default"` when `DB_RLS_ENABLED` is off. With RLS on,
    `"default"` is another tenant's rows, so the worker instead binds
    [`system_tenant_scope()`](../advanced/multi-tenancy.md#system-tenant-scope)
    around the job — no tenant id is set at all.
    rq 2 and rq 3 are both supported.

```python
from baselith.core.task_queue import enqueue_task, schedule_task

# Immediate execution on the configured default queue
# (TASK_QUEUE_DEFAULT_QUEUE, "default" out of the box)
job_id = enqueue_task(document_ingestion, document_id="doc-123")

# Choose a queue (configured queues: default, documents, analysis)
job_id = enqueue_task(urgent_analysis, payload, queue="analysis")

# Run after a delay (seconds)
job_id = schedule_task(scheduled_cleanup, 3600)  # 1 hour from now
```

---

## Scheduler

For full control (timeouts, retries, scheduled times) use `TaskScheduler` via
`get_task_scheduler()`. Recurring schedules are *not* built into the RQ
scheduler itself — drive them from cron or APScheduler calling `enqueue_*`, or
use [`CronExpression`](#cron-expressions-cronexpression) with the
[`WorkflowScheduler`](workflows.md#scheduled-workflows-workflowscheduler) for
in-process recurring workflows.

```python
from datetime import datetime, timezone
from baselith.core.task_queue.scheduler import get_task_scheduler

scheduler = get_task_scheduler()

# Immediate, with options
job_id = scheduler.enqueue(
    my_task_fn,
    arg1, arg2,
    queue_name="default",  # omit to use TASK_QUEUE_DEFAULT_QUEUE
    job_timeout=300,     # seconds
    result_ttl=86400,
    failure_ttl=604800,
    retry_count=3,       # exponential backoff — see Retry Configuration below
    retry_delay=60,      # base delay before the first retry (seconds)
    meta={"source": "api"},
    job_id="ingest-doc-123",  # explicit id: re-enqueuing it replaces the pending job
    kwarg1="value",
)

# Run at a specific time
job_id = scheduler.enqueue_at(generate_report, datetime(2026, 12, 31, 23, 59))

# Run after a delay (seconds)
job_id = scheduler.enqueue_in(cleanup_old_data, 3600)

# Inspect / cancel
info = scheduler.get_job(job_id)     # dict | None
scheduler.cancel_job(job_id)         # bool
```

### Retry Configuration

The scheduler uses RQ's native `Retry` object internally. Pass `retry_count=N`
when enqueuing — the scheduler builds an `rq.Retry` with an **exponential
backoff schedule**, not a bare `max=N`:

```python
job_id = scheduler.enqueue(
    my_task_fn,
    arg1, arg2,
    retry_count=3,     # 3 retries, backing off from retry_delay
    retry_delay=60,    # base delay before the first retry (seconds)
    job_timeout=300,   # 5 minute timeout
)
```

`retry_delay` (default `TASK_QUEUE_DEFAULT_RETRY_DELAY`, `60`) is the base of
`baselith.core.task_queue.scheduler.retry_intervals(count, base_delay)`, which returns
one interval per retry — `[base, 2*base, 4*base, ...]` — capped at
`MAX_RETRY_INTERVAL_SECONDS` (3600s). `Retry(max=n)` alone retries with no
delay at all, so a job whose dependency is briefly down would previously
exhaust its whole retry budget in under a second and be dead-lettered before
that dependency could plausibly recover.

### Admission control (`TASK_QUEUE_MAX_QUEUE_DEPTH`, `TASK_QUEUE_MAX_TENANT_INFLIGHT`)

Without a cap, a producer that enqueues faster than the workers drain grows the queue
without bound and every other tenant's jobs wait behind it. Two caps, **both off (`0`)
by default** so nothing changes until a deployment sets them, refuse the work at the
door (`baselith/core/task_queue/admission.py`, checked by `TaskScheduler.enqueue` before
the job is created or a status written):

| Cap | Refuses when | `/agent/async` answers |
| --- | --- | --- |
| `TASK_QUEUE_MAX_QUEUE_DEPTH` | the target queue already holds this many *waiting* jobs (capacity of the service) | `503` + `Retry-After` |
| `TASK_QUEUE_MAX_TENANT_INFLIGHT` | the tenant already has this many jobs *queued or running* (fairness) | `429` + `Retry-After` |

A refusal raises `TaskAdmissionError` (`reason` is `queue_full` or `tenant_busy`,
`retry_after` in seconds) from `enqueue` and `enqueue_task`; callers other than the HTTP
route decide for themselves. The per-tenant count is a Redis sorted set per tenant
(`task:inflight:<tenant>`, job id to deadline): a job is added at admission, removed when
its status turns terminal (`TaskTracker.set_status` with `completed`, `failed` or
`cancelled`), and stops counting at its own deadline (timeout times attempts, plus an
hour) if it was lost with its worker, so a crashed worker cannot hold a tenant's slots
forever. The slot is taken *before* the count, so two concurrent enqueues can both be
refused at the boundary but never both admitted over it; an enqueue that fails after
admission gives its slot back. Only `enqueue` is checked; `enqueue_at`/`enqueue_in`
(delayed work) are not. The worker model is unchanged: one job per process.

### Idempotent enqueue (`job_id`)

`enqueue`/`enqueue_at`/`enqueue_in` accept an explicit `job_id`. Enqueueing
the same id twice **replaces** the pending job in RQ rather than queueing a
second one — the way a caller makes its own retries idempotent (e.g. a
webhook handler that may be invoked more than once for the same event).

---

## Cron Expressions (`CronExpression`)

`baselith.core.task_queue.cron.CronExpression` (re-exported at the package level) is a
**pure-stdlib** parser for classic 5-field cron expressions
(`minute hour day-of-month month day-of-week`). Supported syntax per field:
`*`, single numbers, ranges (`1-5`), steps (`*/15`, `1-30/5`), and lists
(`1,15,30`). Day-of-week runs 0–6 with 0 = Sunday; `7` is accepted as an alias
for Sunday.

```python
from datetime import UTC, datetime
from baselith.core.task_queue import CronExpression

expr = CronExpression.parse("*/15 9-17 * * 1-5")   # ValueError when malformed
expr.next_after(datetime(2026, 1, 5, 10, 7, tzinfo=UTC))
# datetime.datetime(2026, 1, 5, 10, 15, tzinfo=datetime.timezone.utc)
```

- `parse(expr)` raises `ValueError` on wrong field count, non-numeric tokens,
  out-of-range values, inverted ranges, zero steps, or empty list items —
  malformed schedules fail at registration, not at fire time.
- `next_after(dt)` returns the next matching **UTC** instant strictly after
  `dt` (naive datetimes are treated as UTC; seconds truncated). It raises
  `ValueError` when no occurrence exists within roughly four years (e.g.
  `0 0 31 2 *`).
- Day matching follows standard (Vixie) cron semantics: when **both**
  day-of-month and day-of-week are restricted (neither raw field starts with
  `*`), a day matches if it satisfies *either* field; otherwise both apply.

The
[`WorkflowScheduler`](workflows.md#scheduled-workflows-workflowscheduler)
is the consumer that ships with the framework: it runs cron-scheduled
workflow definitions.

---

## Task Status Tracking

`TaskTracker` (in `baselith.core.task_queue.status`) persists status/progress in Redis.
Construct it directly with a connection, or use the lazy singleton
`get_task_tracker()`. All methods are synchronous.

```python
from baselith.core.task_queue.status import get_task_tracker, TaskStatus

tracker = get_task_tracker()  # uses the shared queue Redis connection

# get_status returns a plain dict (or None if unknown)
status = tracker.get_status(job_id)
if status:
    print(status["status"])    # "queued" | "running" | "retrying" | "completed" | "failed" | ...
    print(status["progress"])  # float 0-100
    print(status.get("result"))

# Lifecycle helpers (typically called from inside the worker)
tracker.mark_started(job_id)
tracker.update_progress(job_id, 50.0, "halfway")
tracker.mark_completed(job_id, result={"chunks": 42})
tracker.mark_failed(job_id, error="boom")
```

`TaskStatus` is a `str` enum: `PENDING`, `QUEUED`, `RUNNING`, `RETRYING`,
`COMPLETED`, `FAILED`, `CANCELLED`.

!!! warning "Pass `result` and `message` by keyword"
    `mark_completed(task_id, result=None, message="Task completed")` takes the
    **result before the message**. A positional message such as
    `mark_completed(job_id, "done", result=data)` binds `"done"` to `result` and
    raises `TypeError: got multiple values for argument 'result'` after the job
    has already succeeded. Write `mark_completed(job_id, result=data, message="done")`.

### Who may read a record

The record is keyed by job id alone, so it also stores its owner:
`TaskScheduler.enqueue`/`enqueue_at` (and therefore `enqueue_task` /
`schedule_task`) pass the job's `tenant_id` from its metadata to
`set_status(..., tenant_id=...)`. Later updates omit it and the hash keeps the
original value. The user who queued the job is stored the same way, from the
`principal` of its metadata.

Anything that serves a record to a person should read it with
`get_status_for_caller(job_id, tenant_id, caller)`. It returns `None` for an unknown
id, for another tenant's record and for a job another user queued: a result holds
what that user asked and was told. A job that recorded nobody (queued from code, or
before the user was stored) is nobody's to read, the rule
[runs](orchestration.md) already follow. `caller=None` is for a deployment that
authenticates no one, and reads only the jobs that recorded nobody.

`get_status_for_tenant(job_id, tenant_id)` checks the tenant alone, for code that
acts for the whole tenant. `get_status()` stays unscoped for trusted internal use.

### What the worker logs about a job

RQ describes a job by the call that started it, arguments included, and its worker
logs that line: for an agent run, the question a user asked. `TaskScheduler`
describes a job by the name of its function instead, and the worker does not print
descriptions, so a job queued directly through RQ is covered too. The arguments are
also removed from the record of a failed job, which a log exporter would have sent.
Look a job up by its id. The text of an exception is still logged.

### Reporting progress from inside a job

```python
from baselith.core.task_queue.status import update_job_progress, get_job_status

def process_document(document_id: str) -> dict:
    update_job_progress(25, "Loading")
    # ... work ...
    update_job_progress(100, "Indexed")
    return {"status": "indexed", "chunks": 42}

# Combined RQ + tracker view (dict | None)
full = get_job_status(job_id)
```

---

### Running async code in a job

A job is a plain function. To run a coroutine in it, use `run_in_job_loop`, not
`asyncio.run`:

```python
from baselith.core.task_queue.job_loop import run_in_job_loop


def rebuild_report(report_id: str) -> int:
    return run_in_job_loop(_rebuild(report_id))
```

It closes the async database pools the job opened before the loop ends. With
`asyncio.run` a job that finishes while the pool is still opening connections never
returns: a pool worker takes the loop's cancellation for a failed connection and tries
again, and the job stays "running" until its timeout kills it. A pool that was already
open is left alone.

Several coroutines that should share one loop, and so one pool, go through `job_loop()`:

```python
from baselith.core.task_queue.job_loop import job_loop

with job_loop() as runner:
    for path in paths:
        runner.run(_ingest(path))
```

---

## Async Agent Runs (`/agent/async`)

The queue machinery (RQ workers, TaskTracker, dead-letter, webhooks) long
existed, but only documents/indexing were enqueueable — an *agent request*
could not run async. `baselith/core/task_queue/jobs/agent_run.py` closes that gap:
`run_agent_task(query, conversation_id=None)` executes one chat/agent request
on a worker, tracks its lifecycle in the TaskTracker, and emits a terminal
webhook so callers can subscribe instead of polling.
The webhook is published under the **tenant that ran the job** — the worker
binds it from the job metadata, and a run finished by the recovery sweep is
re-bound to its checkpoint's tenant before the notifier runs — so only that
tenant's subscribers receive the answer.

A run's conversation history belongs to **the user who enqueued it**. The job
carries the request's [agent principal](#who-a-job-runs-as) but no `user_id`
(that key would rebind where a `personal` plugin keeps its data), and the history
key reads the principal's user when no user context is bound
(see [Chat › Conversation History](chat.md#conversation-history)). Two users who
post the same `conversation_id` therefore get two separate conversations, and a
user's queued turns continue the same conversation as their `POST /chat` turns.

With [user memories](user-memories.md) on, the user's message is read for them before the
job's event loop closes: after the result is published, for at most
`USER_MEMORY_TIMEOUT_SECONDS`. A failure there is logged and does not fail the job.

A queued run has the same token cap as a request (`ORCHESTRATOR_LOOP_MAX_TOKENS`), because
the orchestrator's loop budget enforces it. It is **not** under the graph query and hop
limits: `CostControlMiddleware` opens that context for HTTP requests (and the chat
WebSocket does so per turn), and a worker opens none, so the `cost_controller.track_*`
calls are no-ops there. The job timeout bounds it too.

The `api-routers` plugin exposes it over HTTP (authenticated via
`require_user`):

| Method & path | Response |
| ------------- | -------- |
| `POST /agent/async` — body `{"query": "...", "conversation_id": null}` | `202` with `{"task_id": ..., "status_url": "/v1/agent/status/{task_id}"}` and the same URL in `Location` (unprefixed when `API_V1_ENABLED=false`); `503` when the queue is unavailable or full, `429` when the tenant is over its in-flight cap (both with `Retry-After`, only when [admission control](#admission-control-task_queue_max_queue_depth-task_queue_max_tenant_inflight) is configured) |
| `GET /agent/status/{task_id}` | The TaskTracker record (`status`, `progress`, `result`, `tenant_id`, ...); `404` for an unknown task id **or one queued by another user or tenant** (indistinguishable by design), `503` when the tracker is unreachable |

```bash
curl -X POST http://localhost:8000/agent/async \
  -H "Content-Type: application/json" \
  -d '{"query": "Summarize the Q3 incident reports"}'
# {"task_id": "…", "status_url": "/v1/agent/status/…"}
```

Lifecycle on the worker:

1. `mark_started` in the TaskTracker (`Agent run: <query prefix>`).
2. The job runs the standard chat pipeline (`chat_service.handle_chat_async`)
   and stores `{"answer": str, "metadata": dict}` as the task result.
3. A terminal webhook fires **best-effort**: `agent.completed` with
   `{task_id, answer, metadata}` on success, `agent.failed` with
   `{task_id, error}` before the exception is re-raised on the **last**
   failed attempt (RQ then records the failed job and the
   [dead-letter machinery](#dead-letter-queue-dlq) applies). A webhook outage
   never fails a finished run. The event goes through `WebhookService.publish`, so
   with `WEBHOOK_OUTBOX_ENABLED` it is queued in the
   [transactional outbox](webhooks.md#transactional-outbox-webhook_outbox_enabled)
   and a worker killed right after the run still has it delivered.
4. Failure is terminal only when RQ will not run the job again. The run is
   enqueued with the default retry policy (`TASK_QUEUE_DEFAULT_RETRY_COUNT`,
   `3`), so an attempt that raises while the job still has `retries_left`
   records the **non-terminal** status `retrying` (`mark_retrying`, with the
   attempt's `error`) and emits no webhook; the next attempt moves it back to
   `running`. Only the attempt that exhausts the budget — or a job enqueued
   without retries — marks `failed` and emits `agent.failed`. Pollers should
   stop on `completed`, `failed` or `cancelled` only.
   A run that *returns* a failure, because the model was down or a cap was hit, fails
   the job like one that raises (`AgentRunFailedError`, with the run's `error_code`):
   before, the task was `completed` with the error text as its answer. A refused
   request and a spent budget fail at once, whatever retries are left, because the next
   attempt would end the same way.
5. **A run that pauses for human approval is not completed.** When the
   checkpointed run stops at an approval gate, the job records the status
   `awaiting_approval` (message `Agent run <run_id> is awaiting approval`)
   with the result `{answer, metadata, awaiting_approval: true, run_id,
   pending_approval: {tool_name, category}}` — `answer` is only the pause
   notice — and emits `agent.awaiting_approval` with the same fields.
   `agent.completed` is never emitted for a pause. The job itself has ended,
   so it stops counting against its tenant's
   [in-flight cap](#admission-control-task_queue_max_queue_depth-task_queue_max_tenant_inflight).
   Decide with `POST /approvals/{run_id}/decision` and resume with
   `POST /approvals/{run_id}/resume`; that route resumes the run in the
   request, returns its result, and reports it on the task (`completed`,
   `failed`, or paused again) with the matching webhook. If that resume is
   interrupted, the recovery sweep finishes the run and reports it the same way.
6. **Every attempt is the same durable run.** The run id is derived from the
   RQ job id (`agent_job_run_id(job_id)`), so a retry resumes the run's
   checkpoint — completed tool and LLM steps replay, the tool ledger matches
   the effects the failed attempt caused — instead of starting over, and a
   retry of a run that already completed returns its recorded answer (see
   [stable run ids](orchestration.md#stable-run-ids-for-chat-requests-and-queued-jobs)).
7. **A worker that dies mid-run still reports.** The API's recovery sweep may
   finish the run first; the run carries a `task_queue.agent_run` completion
   notifier, so the sweep calls `notify_resumed_run`, which marks the
   TaskTracker `completed` / `failed` (or `awaiting_approval`, with
   `agent.awaiting_approval`, when the resumed run paused) and emits the same
   terminal webhook.
   Delivery is at-least-once: a later RQ retry of the job returns the recorded
   answer and notifies again.
8. **A killed run is `failed` only when nothing will run it again.** A job killed
   from outside (out of memory, node lost) cannot mark its own task, which used
   to stay `running` until its record expired. Until then the status does not
   change; it becomes `failed`, with `agent.failed`, as soon as one of these is
   true and RQ has no retry left:

   | Situation | Who marks the task `failed` |
   |---|---|
   | The recovery sweep gave the run up: silent for `ORCHESTRATOR_RECOVERY_STALE_AFTER_SECONDS` (30 minutes) | The sweep, also with `ORCHESTRATOR_CHECKPOINT_RESUME_ON_STARTUP=false` |
   | The recovery sweep gave the run up: resumed `ORCHESTRATOR_RECOVERY_MAX_RESUME_ATTEMPTS` times (3) without completing a step | The sweep |
   | No sweep can see the run: checkpoints off or in memory, killed before the first checkpoint, or both sweeps off | A small follow-up job (`settle_dead_agent_run`) that the worker queues when it finds the job dead |

   A task that already ended (completed, cancelled) is never changed. The
   follow-up job reads the checkpoint settings of the **worker**, so give the
   worker and the API the same ones.

Both routes call the synchronous queue/tracker clients through
`asyncio.to_thread`, so a slow Redis never blocks the event loop. Query length
is capped at 8000 characters at the API boundary. See
[Webhooks](webhooks.md) for subscribing to the terminal events.

---

## Running Workers

`start_worker(concurrency=N)` (what `baselith queue worker --concurrency N`
calls) runs one worker in the calling process when `N == 1`. With `N > 1` the
calling process becomes a `WorkerSupervisor` over `N` child workers:

- **Stop signals reach every worker.** Kubernetes signals PID 1 only; the
  supervisor forwards SIGTERM/SIGINT to each child, where RQ runs its warm
  shutdown (a second signal is RQ's cold shutdown). It then joins them for at
  most `stop_timeout` (100 s, inside the chart's 120 s worker grace and the
  compose files' `stop_grace_period: 120s`),
  terminates what is still running and finally kills it, so the pod always
  exits instead of hanging until SIGKILL.
- **A dead worker is replaced.** A child that exits while the supervisor is
  not stopping is restarted, with per-slot exponential backoff (1 s doubling
  to 60 s; a child that ran for at least a minute restarts at once), logged as
  `rq_worker_child_exited`.
- **Bounded Redis connects.** Each worker's connection carries the
  task-queue `socket_connect_timeout` and `health_check_interval`. Its
  `socket_timeout` is left to RQ, which raises it to `dequeue_timeout + 10` so
  the blocking dequeue (BLPOP) is never cut short.
- **Job imports are loaded once, before the first job.** RQ forks a work horse
  per job, and the job modules import their dependencies inside their functions
  (so that the API process, which only enqueues, does not load the agent stack).
  Left to the job, those imports were repeated in every fork and discarded with
  it. Each worker process (the calling one when `N == 1`, every child
  otherwise) now calls `preload()` (`baselith/core/task_queue/jobs/__init__.py`)
  before it starts taking jobs: it imports the job modules and what they import
  on first use, then calls `gc.freeze()`, so that a collection in a work horse
  does not touch, and so copy, the pages it shares with the worker. Measured
  locally: 8 of 8 modules preloaded, 142 more modules and 121 ms once in the
  worker, after which a forked child imports no further module (0.1 ms). A
  module that fails to import is logged as `worker_preload_failed` and skipped:
  the worker still starts, and the job that needs the module imports it on
  demand.

### What a worker sets up

A worker used to start with none of what the API sets up at boot: an agent run queued with
`POST /agent/async` found no plugin, so no intent, tool or policy of theirs, and its logs,
traces and audit records were lost. The worker now does that setup, split across the fork
(`baselith/core/bootstrap/worker.py`):

| When | What |
|---|---|
| Once, before the first job | Logging at the configured level and format, with secrets masked. The configuration checks. Error tracking. The code of the enabled plugins and of the jobs is imported, so every job inherits it |
| Around every job, in its process | The durable audit trail and the trace exporter are opened, and written out when the job ends (at most 3 s, and [0.5 s while the collector is down](#when-the-trace-collector-is-down); a job's process leaves without the usual exit hooks). Spans carry the worker as the instance, not the short-lived process |
| In an agent run, before the run | The plugins are started, as the API starts them (`PLUGIN_AUTO_LOAD` applies). One that fails to start is logged, and the run goes on without it |
| In an agent run, after the run | Pending memory writes, the plugins' background tasks and the plugins are stopped, in at most 15 s |

**A worker may now refuse to start.** It does so where the API does: when the audit trail
must be keyed and there is no key, and when `BASELITH_COMPLIANCE_PROFILE_STRICT` is on and the
configuration has a gap. With several workers the supervisor checks first, so it does not
restart children that would be refused.

**A plugin's `initialize()` runs once per agent job**, in the job's process, and several may
run at once. Keep what there must be only one of in the API:

```python
from baselith.core.lifecycle import ProcessRole, process_role

if process_role() is not ProcessRole.WORKER:
    registry.spawn_task(self.metadata.name, self._poll_forever())
```

To keep a plugin out of the workers without touching its code, for example one that holds a
port or a single connection to an outside service, say so in its block of
`configs/plugins.yaml`. In the API nothing changes:

```yaml
my-poller:
  enabled: true
  worker: false
```

An agent run in the worker then finds none of its intents, tools or policies.

Other jobs start no plugin. These stay in the API process: the external MCP servers of
`MCP_SERVERS`, the prompt sync, the run-events bridge, online evaluation, and every periodic
sweep (retention, erasure requests, crash recovery).

The cost, measured locally with the nine bundled plugins: about 0.75 s more once at worker
start, and no import left for the jobs.

### When the trace collector is down

The process of a job waits for its spans to leave, and a collector that does not answer
used to cost every job three seconds. The worker now remembers how the last flush went
(`baselith/core/bootstrap/_job_flush.py`):

- The first job waits up to 3 s. While the collector stays down, each one after it waits
  **0.5 s at most**, except for one job a minute that waits 3 s again. That one is how a
  collector that is back but slow is found.
- Every job still tries to send. The first flush that ends puts the full time back:
  nothing has to be restarted, and no job skips the flush.
- The audit trail is written first and always has the full time.
- Spans that did not leave are counted in
  `baselith_telemetry_spans_dropped_total{reason="flush_timeout"}`, and in the
  `job_flush_incomplete` line of the log.

Each worker process remembers for itself, so with `--concurrency N` each of the `N` has its
own first wait.

### Usage a job bills

Most jobs run with no plugin started, so a plugin's usage sink (the observer a per-plugin
cost ledger subscribes with) does not run with them. `TenantAwareWorker.perform_job`
therefore collects every LLM turn the job bills, with the tenant, user and plugin
the job was enqueued under (`meta["plugin"]`), and pushes them to a capped Redis
list (`baselith:llm:usage_outbox`: at most 100,000 records, expiring after 14
days) when the job ends, success or failure, before the work horse exits. A
process that runs sinks calls `deliver_worker_usage()` on a timer to replay them
under that identity. Enqueue a plugin's job with `meta["plugin"]` set, or its
usage arrives unattributed. In an agent run the plugins are started, and the
turn still goes through the outbox only, so it is never counted twice.
`BASELITH_WORKER_USAGE_OUTBOX=false` turns the hand-off off at the workers, and the sinks
of an agent run are then called directly; see
[Services › Usage billed in a queue worker](services.md#usage-billed-in-a-queue-worker).

## Worker Monitoring

`WorkerMonitor` (in `baselith.core.task_queue.monitor`) inspects RQ workers and queues.
It is synchronous; use it directly or via `get_worker_monitor()`.

```python
from baselith.core.task_queue.monitor import get_worker_monitor

monitor = get_worker_monitor()

# Active workers -> list[WorkerInfo]
for w in monitor.get_workers():
    print(f"{w.name}: {w.state}, current job: {w.current_job}")

print(monitor.get_worker_count())          # int

# Per-queue stats -> QueueInfo | None
info = monitor.get_queue_info("default")
if info:
    print(info.job_count, info.failed_job_count)

all_queues = monitor.get_all_queues()      # list[QueueInfo]

# Overall health -> dict
health = monitor.get_health_status()
print(health["status"])  # "healthy" | "degraded" | "unhealthy"

# Maintenance
monitor.clean_failed_jobs("default")       # int removed
monitor.retry_failed_job(job_id)           # bool
```

!!! warning "No `get_queue_stats`"
    `WorkerMonitor` has no `get_queue_stats()` method. Use `get_queue_info`
    / `get_all_queues` (returning `QueueInfo` dataclasses) or
    `get_health_status()` for an aggregated dict.

`WorkerInfo` fields: `name`, `state`, `queues`, `current_job`,
`successful_jobs`, `failed_jobs`, `birth_date`, `last_heartbeat`.
`QueueInfo` fields: `name`, `job_count`, `started_job_count`,
`deferred_job_count`, `finished_job_count`, `failed_job_count`.

### The queue on the API's `/metrics`

A queue nobody serves makes no noise: the API goes on accepting work and answers 202.
The worker cannot report it, since the worker is what is missing. So the API does
(`baselith/core/task_queue/queue_stats.py`), reading Redis when Prometheus scrapes it:

| Series | Labels | Meaning |
| --- | --- | --- |
| `baselith_queue_stats_up` | | `1` when Redis answered, `0` when it did not |
| `baselith_queue_depth` | `queue` | Jobs waiting to be taken. Delayed and running jobs are not in it |
| `baselith_queue_oldest_job_age_seconds` | `queue` | How long the next job to be taken has waited, `0` when the queue is empty |
| `baselith_queue_workers` | `queue` | Workers registered for the queue. A killed one disappears when RQ's heartbeat expires, up to eight minutes later |
| `baselith_queue_dead_letter_jobs` | | Jobs in the dead-letter queue, within its retention |

- One read for all of them, in one script, and at most one every five seconds however
  many scrapes arrive. Each replica reads for itself and reports the same numbers:
  aggregate with `max`, not `sum`.
- While Redis does not answer, `baselith_queue_stats_up` is `0` and the other series are
  absent: an old value would read as a healthy queue. The rest of `/metrics` is served as
  usual, at most two seconds later.
- The queues are those of `TASK_QUEUE_QUEUES`, read in the **API's** environment.
- A deployment with no `TASK_QUEUE_REDIS_URL` or `QUEUE_REDIS_URL`, whose API never
  enqueued anything, has none of these series.

The alerts on them are in
[Observability › Queue, pool and recovery](../advanced/observability.md#queue-pool-and-recovery).

### What the jobs count: the worker's own `/metrics`

LLM calls, cost, tool failures, guardrails: what a job counts is counted in the job's
process, which ends with it, and the API's `/metrics` knows nothing of it. Two variables
make the worker serve it:

```env
TASK_QUEUE_METRICS_PORT=9091
PROMETHEUS_MULTIPROC_DIR=/tmp/prometheus
```

`GET /metrics` on that port then returns the sum over all the jobs since the worker
started. The Compose files and the Helm chart set both (see
[Deployment › Prometheus Metrics](../advanced/deployment.md#prometheus-metrics)); started
by hand, a worker opens no port.

**Why an endpoint in the worker.** The process you start, the worker or the supervisor of
several, outlives every job, so it can answer for them (`metrics_endpoint.py`). Jobs leave
their counts in files, as the workers of a multi-process API do. A push gateway would be
one more service to run, and would keep the numbers of workers that are gone. Sending the
counts to the API through Redis would lose them with Redis, and would mix two processes
in one target.

- **Credential.** The rule of the API's endpoint: `METRICS_USERNAME` / `METRICS_PASSWORD`,
  unless `METRICS_AUTH_REQUIRED=false`. The admin credential is **not** accepted here:
  the lockout that protects it lives in the API. With no password every scrape is
  refused, and the log says so (`worker_metrics_locked`). The port is bound on every
  interface, because the scraper is another host: do not publish it.
- **It never stops a worker.** A port that is taken or a missing
  `PROMETHEUS_MULTIPROC_DIR` is logged as an error (`worker_metrics_not_served`), and jobs
  are served all the same.
- **The files do not pile up.** When a job ends, the worker adds its files to one set and
  deletes them, so the directory keeps the size of the processes that run. A killed job
  keeps what it had counted. The directory is cleared when the worker starts, which reads
  as a counter reset. Use one directory per worker: two containers must not share it.
- **Not there:** exemplars, the `process_*` series, and the gauges read from live state
  (database pool, circuit breakers).
- **One case can count twice.** A worker killed with SIGKILL in the instant between writing
  the new sum and deleting the files it came from leaves both. The next start clears them.

Measured on a laptop, folding the files costs about 9 ms per job, after the job.

### Custom metrics

A metric a job defines with `prometheus_client` is served with the others, as long as its
module is imported by the worker or the job. Give a `Gauge` a `multiprocess_mode`: the
default keeps one series per process.

---

## Dead-Letter Queue (DLQ)

RQ keeps failed jobs in a per-queue `FailedJobRegistry` that expires after
`failure_ttl` (7 days). The DLQ adds a **durable** store for jobs that exhaust
their retries, with failure context and first-class replay.

The worker wires it automatically. A job with no retries left is recorded when:

| What happened | Recorded by | `error` in the record |
|---|---|---|
| The job raised | `dead_letter_handler` | The exception's message, or its class name when it has none |
| The job's process died (out of memory, a crash in native code, the time limit) | `job_killed_handler` | `The process running the job was killed by SIGKILL (often out of memory)`, the exit code, or that it ended without a result |
| The whole worker died with the job in flight (node lost, container killed) | `dead_letter_handler`, called by the next worker's maintenance pass | `AbandonedJobError` |

The third case is noticed late: RQ waits for the job's heartbeat to expire, and a running
worker looks for such jobs about every ten minutes. It needs rq 2 or later: rq 1 only moves
the job to its failed registry. RQ's normal handling still runs in all three. A job stopped
on request is not recorded.

```python
from baselith.core.task_queue import get_dead_letter_queue

dlq = get_dead_letter_queue()

dlq.count()                       # number of dead-lettered jobs
records = dlq.list(limit=50)      # most-recently-failed first
rec = dlq.get(job_id)             # full DeadLetterRecord (error, traceback, ...)

new_id = dlq.replay(job_id)       # re-enqueue onto the original queue
dlq.purge(job_id)                 # drop one record
dlq.purge_all()                   # clear the DLQ
```

Each `DeadLetterRecord` stores `func_name`, `origin_queue`, `error`,
`traceback`, `failed_at`, `tenant_id`, redacted `args_repr`/`kwargs_repr` (for
a human reading a dashboard) and redacted `args_json`/`kwargs_json` (for
replay). Replay requeues the live RQ job when it still exists; once that has
expired, it rebuilds the call from `func_name` plus the stored JSON — so a job
can still be replayed after the RQ `failure_ttl` window.

!!! warning "Hardened against unpickle-RCE and secret leakage"
    - **No more pickle.** Older records also carried `payload_b64`, a base64
      dump of the RQ job's pickled payload, replayed by unpickling it through
      `Job.restore`. Anyone who could write to the queue's Redis could shape
      those bytes — a replay click away from arbitrary code execution.
      `payload_b64` is **no longer written** (kept only so pre-upgrade
      records still load) and replay never unpickles anything.
    - **Redacted before storage.** Call arguments cross
      `baselith.core.observability.redaction.redact_sensitive` before they are stored,
      so a job that took an API key does not sit in Redis under a key with no
      TTL. Replay re-runs with the *redacted* values — a job whose argument
      really was a secret must be re-enqueued by its owner, not replayed.
    - **A dotted reference is not enough to import.** Replay checks
      `func_name` against `TASK_QUEUE_DLQ_REPLAY_ALLOWED_MODULES` — a
      well-formed dotted path (`os.system` qualifies) is refused before
      anything is imported unless its module prefix is allow-listed.
    - **Unavailable is not empty.** A call whose arguments could not be
      captured (unserialisable, over ~4000 encoded characters, or a redaction
      failure) stores a sentinel and is **refused at replay** rather than
      replayed as a no-argument call — silently dropping every argument the
      job was supposed to carry would be worse than not replaying it at all.
      A genuinely empty call (`args=()`, `kwargs={}`) still replays fine.
      `DeadLetterError` is raised for every refusal above (missing/malformed
      function reference, disallowed module, unreadable or uncaptured
      arguments), always before the queue is touched.

Records also expire: `dlq_retention_seconds` (default 7 days, matching
`failure_ttl`) bounds the Redis hash's TTL, and every read (`count()`,
`list()`) and write prunes anything past that horizon from the sorted-set
index, deleting the hash too. A quiet DLQ therefore still sheds old records,
including ones dead-lettered before retention existed, which carry no TTL.
`0` disables expiry for a deployment that prunes the DLQ by hand.

Admin HTTP endpoints (Basic Auth) expose the same operations:

| Method | Path | Action |
|---|---|---|
| `GET`    | `/admin/dlq`                | List (paginated) + total |
| `GET`    | `/admin/dlq/{job_id}`       | Full detail incl. traceback |
| `POST`   | `/admin/dlq/{job_id}/replay`| Re-enqueue |
| `DELETE` | `/admin/dlq/{job_id}`       | Purge one |
| `DELETE` | `/admin/dlq`                | Purge all |

---

## Trace propagation across the queue boundary

A queued job runs minutes later in another process, and until
`baselith/core/task_queue/trace_context.py` existed it started a trace of its own — the
request that enqueued it and the work it caused were two unrelated traces, so
a failure in the background job was invisible from the span that asked for it.

`ambient_job_meta()` (used by every `TaskScheduler.enqueue*` call) now also
calls `inject_trace_context(meta)`, which writes the active span's W3C
`traceparent` (plus `tracestate`/`baggage` when present) into the job's
metadata — the same carrier HTTP uses. On the worker side, `TenantAwareWorker`
wraps every `perform_job` in `consumer_span(job, queue_name)`
(`baselith.core.task_queue.trace_context`): a `CONSUMER`-kind OTel span parented on
that carrier, tagged with the standard `messaging.*` semantic-convention
attributes (`messaging.system="rq"`, `messaging.destination.name`,
`messaging.message.id`, `code.function.name`) — never the job's arguments,
since those can carry user content or credentials and a span is not an audit
record.

Everything here is best-effort by construction: no OTel SDK, a broken tracer,
or a malformed carrier degrades to "no span" — never a failed job. See
[Observability](../advanced/observability.md) for the collector/exporter side
of the same trace.

### What a job logs

`TenantAwareWorker` also binds a log context around `perform_job`
(`job_log_context`), so each line the job writes can be found by what it was doing:

| Field | Value |
| --- | --- |
| `tenant_id` | The tenant the job runs as |
| `job_id` | The RQ job id |
| `run_id` | The agent run, for `run_agent_task` jobs only |

The fields are on the lines of every logger, a plugin's or a library's included, on
the console and in the [OTLP log export](observability-module.md#log-export-over-otlp-otel_logspy),
with telemetry on or off. The lines written while the job's process flushes its
telemetry and exits have them too. The context is isolated: neither these fields nor
what the job bound itself with `bind_context` or structlog reaches the next job, also
when the job raised.

## Who a job runs as

A job runs in another process, long after the request that enqueued it. The
tenant and the trace already crossed that boundary; the identity did not, so a
job started by a delegated agent ran with no trace of the agent or of what it
was granted.

`ambient_job_meta()` now also writes the request's
[agent principal](auth.md#the-agent-principal) into the job's metadata
(`meta["principal"]`: identifiers and granted scope names, never a token), and
`TenantAwareWorker` binds it for the duration of `perform_job` and releases it
afterwards, whatever the job does. Audit records, tool-hook events and approval
requests raised by the job therefore name the user and the client. A job
enqueued with nothing bound carries nothing and runs as before.

The principal is the cap a job runs under, so it is protected on both sides of the
queue. A caller's explicit `meta` never replaces it: the ambient principal is kept,
and one supplied where none is bound is dropped. On the worker only the absence of
the record means "no cap": a record that is present and cannot be read binds a
principal that holds nothing, and so does a principal that could not be written when
the job was enqueued or stored in the dead-letter record. A job that exhausts its retries is kept in the
[dead-letter queue](#dead-letter-queue-dlq) with its principal (`principal` on the
record, empty when it had none), and a replay enqueues it under that principal
again; a record stored before this field replays as it did.

The [run policy](orchestration.md#run-policy) travels beside it, as `meta["run_policy"]`, with the same
protections: a caller's `meta` never replaces it, a replay keeps it, and a record that
cannot be read or was changed locks the job, so that no tool runs. The worker holds the
job to its own policy narrowed by the one the job carries, so a missing record gives
the worker's own.

---

## Configuration

Queue settings come from `baselith.core.config.task_queue.TaskQueueConfig`. The Redis URL
defaults to DB 2; configured queue names default to `default`, `documents`,
`analysis`.

Every setting is read from a `TASK_QUEUE_`-prefixed environment variable. The
broker URL is the one exception: it also accepts the unprefixed
`QUEUE_REDIS_URL`, the name used by `StorageConfig.queue_redis_url` and the
shipped `configs/.env.*` files. Set `QUEUE_REDIS_URL` unless you specifically
need to override it for workers alone.

```env
QUEUE_REDIS_URL=redis://localhost:6379/2
```

| Setting (`TaskQueueConfig`) | Environment variable | Default | Purpose |
| --------------------------- | -------------------- | ------- | ------- |
| `redis_url`                 | `TASK_QUEUE_REDIS_URL` | unset | Broker connection; wins over `QUEUE_REDIS_URL` |
| `queue_redis_url`           | `QUEUE_REDIS_URL`    | `redis://localhost:6379/2` (effective) | Broker connection |
| `queues`                    | `TASK_QUEUE_QUEUES`  | `["default", "documents", "analysis"]` | Known queues |
| `default_queue`             | `TASK_QUEUE_DEFAULT_QUEUE` | `default` | Queue used when none is named — by `enqueue_task`, `schedule_task`, `TaskScheduler.enqueue`/`enqueue_at`/`enqueue_in` and `ScheduledTask` |
| `job_timeout`               | `TASK_QUEUE_JOB_TIMEOUT` | `3600` | Max job runtime (s) |
| `result_ttl`                | `TASK_QUEUE_RESULT_TTL` | `86400` | Result retention (s) |
| `failure_ttl`               | `TASK_QUEUE_FAILURE_TTL` | `604800` | Failed-job retention (s) |
| `default_retry_count`       | `TASK_QUEUE_DEFAULT_RETRY_COUNT` | `3` | Retries when not overridden |
| `default_retry_delay`       | `TASK_QUEUE_DEFAULT_RETRY_DELAY` | `60` | Base delay before the first retry (s); later retries back off exponentially — see [Retry Configuration](#retry-configuration) |
| `max_connections`           | `TASK_QUEUE_MAX_CONNECTIONS` | `50` | Broker connection-pool ceiling; the pool is blocking, so at the ceiling a caller waits up to 5 s for a free connection instead of failing with "Too many connections" |
| `health_check_interval`     | `TASK_QUEUE_HEALTH_CHECK_INTERVAL` | `30.0` | Idle-connection health check (s) |
| `socket_timeout`            | `TASK_QUEUE_SOCKET_TIMEOUT` | `10.0` | Per-command read deadline (s) on the enqueue-side pool, so a Redis that accepts and stops answering cannot hang an enqueue while it holds a pooled connection. Not applied to the worker: its blocking dequeue opens its own connection, which a read deadline would cut short — never hand `get_queue_redis_connection()` to a `Worker` |
| `socket_connect_timeout`    | `TASK_QUEUE_SOCKET_CONNECT_TIMEOUT` | `2.0` | TCP connect deadline (s) for a new task-queue connection |
| `max_queue_depth`           | `TASK_QUEUE_MAX_QUEUE_DEPTH` | `0` (off) | Refuse an enqueue (503) while the queue holds this many waiting jobs — [admission control](#admission-control-task_queue_max_queue_depth-task_queue_max_tenant_inflight) |
| `metrics_port`              | `TASK_QUEUE_METRICS_PORT` | `0` (off) | Port of the worker's own [`/metrics`](#what-the-jobs-count-the-workers-own-metrics). Needs `PROMETHEUS_MULTIPROC_DIR` |
| `max_tenant_inflight`       | `TASK_QUEUE_MAX_TENANT_INFLIGHT` | `0` (off) | Refuse an enqueue (429) while the tenant has this many jobs queued or running |
| `dlq_retention_seconds`     | `TASK_QUEUE_DLQ_RETENTION_SECONDS` | `604800` | DLQ record TTL (s); `0` keeps records forever |
| `dlq_replay_allowed_modules` | `TASK_QUEUE_DLQ_REPLAY_ALLOWED_MODULES` | `["core.", "plugins."]` | Module prefixes a dead-lettered job may be replayed from; empty refuses every replay |

!!! warning "Generic environment names are not read"
    `TaskQueueConfig` used to declare an empty `env_prefix`, which bound every
    field to a bare name — `REDIS_URL` fed `redis_url`, `MAX_CONNECTIONS` fed
    `max_connections`. A host that exported one of those for an unrelated
    service silently redirected the broker, so producers enqueued into a
    database no worker listened on. Those generic names are now ignored; use
    the prefixed names above (or `QUEUE_REDIS_URL`).

---

## Architecture

```mermaid
graph LR
    App[Application] --> |enqueue_task| Redis[(Redis DB 2)]
    Redis --> Worker1[Worker 1]
    Redis --> Worker2[Worker 2]
    Redis --> WorkerN[Worker N]

    Worker1 --> |result| Redis
    Worker2 --> |result| Redis

    App --> |poll| Tracker[TaskTracker]
    Tracker --> Redis
```
