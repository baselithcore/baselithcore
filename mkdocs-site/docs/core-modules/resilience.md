---
title: Resilience
description: Circuit breaker, rate limiting, retry and bulkhead
---

The `baselith/core/resilience` module provides resilience patterns to manage failures and high loads.

---

## Implemented Patterns

| Pattern             | Purpose                               |
| ------------------- | ------------------------------------- |
| **Circuit Breaker** | Prevents cascade failures             |
| **Rate Limiter**    | Limits requests per time unit         |
| **Retry**           | Retries failed operations             |
| **Bulkhead**        | Isolates resources between components |

---

## Module Structure

```text
baselith/core/resilience/
├── __init__.py           # Public exports
├── circuit_breaker.py    # Circuit breaker
├── dependency_timeout.py # Time limit that counts against the dependency
├── rate_limiter.py       # Rate limiting (In-memory & Redis)
├── retry.py              # Retry logic
├── bulkhead.py           # Bulkhead isolation
└── ...
```

---

## Circuit Breaker

Prevents a failed service from causing cascade failures.

Supports **both sync and async** functions — the decorator auto-detects coroutine functions:

```python
from baselith.core.resilience import CircuitBreaker, CircuitBreakerError

cb = CircuitBreaker(
    name="external-api",
    fail_max=5,             # Failures before opening
    reset_timeout=30,       # Seconds before half-open
    half_open_max=3         # Probe requests in half-open
)

# Async decorator (auto-detected)
@cb
async def call_external_api():
    return await httpx.get("https://api.example.com")

# Sync decorator (auto-detected)
@cb
def call_sync_service():
    return requests.get("https://api.example.com")

# Async context manager
async with cb:
    result = await some_async_call()

# Usage
try:
    result = await call_external_api()
except CircuitBreakerError:
    # Circuit open, use fallback
    result = get_cached_result()
```

### Streaming (async generators)

The decorator also wraps **async-generator** functions. It records a failure when
the generator raises **during** iteration — previously a streaming call recorded
success at generator construction and any mid-stream error was a silent no-op, so
a failing streaming LLM call never tripped the breaker. A fully consumed stream
records a success. A stream closed or abandoned before completion counts neither
way, and in a half-open circuit it gives its probe slot back.

Closing the wrapped stream closes the generator behind it before the close
returns (`contextlib.aclosing`). The wrapper used to drop it instead, which left
the provider's HTTP response open, and its connection out of the pool, until the
garbage collector finalised the generator some loop turns later.

### Answers are not outages

An exception class that sets `breaker_neutral = True` is invisible to the
breaker: it is not counted as a failure, and it is not counted as a success
either. Such an error means the dependency answered, and the answer was "no"
for this one request. That says nothing about the other requests (a validation
layer in front of a degraded backend rejects a malformed payload as fast as
ever), so it does not clear the streak of consecutive failures, which would let
one caller keep a degraded provider's breaker shut, and it does not close a
half-open circuit. A rejected half-open probe hands its slot back, so the next
real call decides whether the dependency recovered. The LLM taxonomy marks `LLMClientError` (a 4xx other than 429: a
malformed payload, an unknown model, a bad key) and `LLMRefusalError` this way.
Without it, one caller's bad requests opened the provider's breaker for every
caller. In production, five rejected structured-output schemas from one page
tripped the Anthropic breaker, and the next user's chat turn failed with
`circuit_open` on a healthy provider. Outages (5xx, timeouts, connection errors,
rate limits) still count as before.

### A caller that leaves, a dependency that hangs

Both reach the guarded code as the same `CancelledError`, and they mean opposite
things. The breaker tells them apart by who set the time limit:

| What ended the call | Counted | Half-open slot |
| ------------------- | ------- | -------------- |
| An exception from the dependency | Failure | Circuit reopens |
| A `breaker_neutral` exception | No | Given back |
| The limit of `dependency_timeout(...)` | Failure | Circuit reopens |
| The caller: a disconnected client, `asyncio.wait_for`, a cancelled task | No | Given back |
| A stream closed or dropped before its end | No | Given back |
| `KeyboardInterrupt`, `SystemExit` | No | Given back |

Use `dependency_timeout` around a guarded call when running over is the
dependency's fault, and plain `asyncio.timeout` for a deadline of your own:

```python
from baselith.core.resilience.dependency_timeout import dependency_timeout

async with dependency_timeout(30):       # raises TimeoutError, counts as a failure
    answer = await provider.generate(prompt, model)
```

It limits silence, not length. A provider that reads a streamed answer calls
`restart_dependency_timeout()` for every event it receives, so a model that
reasons for a minute before its first word is not taken for one that hangs.
`at_most` bounds the block whatever arrives, and `counts=False` cuts the call
without blaming the dependency. The LLM fallback chain runs its stages under
this limit: see [Fallback chain](models.md#fallback-chain).

### Circuit States

```mermaid
stateDiagram-v2
    [*] --> Closed
    Closed --> Open: failures >= threshold
    Open --> HalfOpen: timeout elapsed
    HalfOpen --> Closed: success
    HalfOpen --> Open: failure
    HalfOpen --> HalfOpen: probe ended without a verdict
```

A half-open circuit admits `half_open_max` probes and waits for their verdict.
If none comes within another `reset_timeout` (a probe stream that is held open and
never read, for example), a new round of probes is admitted. A half-open circuit
therefore always reaches closed or open again without a restart.

### Thread Safety

The circuit breaker is safe for concurrent use. A **single `threading.Lock`**
guards every state mutation — both the sync path (`call`, `_record_success/failure`)
and the async path (`async_call`). The lock is only ever held across synchronous
work and never across an `await`, so it gives sync threads (e.g. a sync psycopg
pool) and concurrent coroutines genuine mutual exclusion over the same state.

The `OPEN → HALF_OPEN` timeout transition is **idempotent**: only the first
caller past `reset_timeout` flips the state and resets the probe counter, so
`half_open_max` is honoured under concurrency instead of every waiting caller
zeroing the budget and stampeding the recovering service.

The process-wide `get_circuit_breaker(name)` registry is itself lock-guarded, so
concurrent first-time lookups for the same name resolve to a single shared
breaker instance rather than racing to create duplicates.

### Monitoring

```python
stats = cb.get_stats()
print(stats["state"])       # "closed" | "open" | "half_open"
print(stats["failures"])
print(stats["successes"])
print(stats["fail_max"])
```

For a fleet-wide view (dashboards, health surfaces), `all_circuit_breaker_stats()`
returns a read-only snapshot of every registered breaker keyed by name — the
registry itself stays private, so consumers can observe but never mutate:

```python
from baselith.core.resilience import all_circuit_breaker_stats

for name, stats in all_circuit_breaker_stats().items():
    print(name, stats["state"], stats["failures"])
```

The same snapshot is exported to Prometheus as
`baselith_circuit_breaker_state{breaker}` — `0` closed, `1` half-open, `2` open —
one series per breaker in that registry, read when `/metrics` is scraped (see
[Metrics and Monitoring](#metrics-and-monitoring)).

---

## Rate Limiter

Limits the number of requests to protect resources. `RateLimiter(limit, window, backend)` — `limit`/`window` default from config when omitted; the default backend is `InMemoryRateLimiter`:

```python
from baselith.core.resilience import RateLimiter, InMemoryRateLimiter

# 100 requests per 60s window, in-memory backend (default)
limiter = RateLimiter(limit=100, window=60, backend=InMemoryRateLimiter())

async def handle_request(request):
    # check() takes only the key; limit/window are bound to the instance
    result = limiter.check(request.client.host)

    if not result.allowed:
        raise HTTPException(429, f"Too many requests. Retry after {result.retry_after}s")

    return await process_request(request)
```

`check()` returns a `RateLimitResult` with `allowed`, `remaining`, `reset_at`, and
`retry_after`. There is also a boolean shortcut `limiter.is_allowed(key)`.

### Pre-configured limiters

Two module-level helpers return limiters pre-bound to config values:

```python
from baselith.core.resilience import RedisRateLimiter, get_api_limiter, get_llm_limiter

api = get_api_limiter()   # uses api_rate_limit / api_rate_window
llm = get_llm_limiter()   # uses the more restrictive llm_rate_limit / llm_rate_window
llm = get_llm_limiter(backend=RedisRateLimiter())  # any backend
```

!!! warning "Which settings govern what"
    - **HTTP requests** are limited by the security middleware's `RATE_LIMIT_*`
      settings (`RATE_LIMIT_USER_PER_MINUTE`, `RATE_LIMIT_ADMIN_PER_MINUTE`,
      `RATE_LIMIT_WINDOW_SECONDS`, …). `RESILIENCE_API_RATE_LIMIT` and
      `RESILIENCE_API_RATE_WINDOW` only seed `get_api_limiter()`, which no
      framework path calls: they are **Deprecated, no effect**.
    - **Outgoing LLM calls** are limited by `RESILIENCE_LLM_RATE_*`, opt-in
      with `RESILIENCE_LLM_RATE_ENABLED=true` — see
      [LLM call rate limit](#llm-call-rate-limit).

### LLM call rate limit

`baselith.core.services.llm.rate_limit.acquire_llm_call_slot` is awaited on every LLM
generation path, right after the tenant cost gate and before the provider is
contacted: `generate_response()` (after the response cache, so hits are free),
`generate()` (structured / native tool calling), `generate_messages()`,
`generate_response_stream()`, `generate_stream_events()`, `generate_image()`
and the Anthropic batch submission (one slot per job; the sequential fallback
pays one per entry). It is built on `get_llm_limiter()`.

| Setting | Default | Meaning |
| ------- | ------- | ------- |
| `RESILIENCE_LLM_RATE_ENABLED` | `false` | Off = one config read per call, nothing else |
| `RESILIENCE_LLM_RATE_LIMIT` | `20` | Calls per window |
| `RESILIENCE_LLM_RATE_WINDOW` | `60` | Window, seconds |
| `RESILIENCE_LLM_RATE_MAX_WAIT` | `30` | Longest a call waits for a slot; `0` fails immediately |
| `RESILIENCE_LLM_RATE_PER_PROVIDER` | `true` | One window per provider name (`llm:openai`, …); `false` shares `llm:*` |

- **Waits, then fails.** Over the limit the call `asyncio.sleep`s until the
  window frees a slot; past `RESILIENCE_LLM_RATE_MAX_WAIT` it raises
  `LocalLLMRateLimitError` — a subclass of `LLMRateLimitError` (and so of
  `RateLimitError`) with `status_code=None`, `retry_after`, `key`, `limit` and
  `window`. Nothing was sent, so nothing was spent.
- **One slot per logical call.** Transport retries and fallback-chain stages
  do not take extra slots. The key is the calling service's configured
  provider, not a fallback stage that ends up serving the call.
- **Scope: per worker process** with the default local cache. Under
  `WEB_CONCURRENCY=4` a limit of 20/min is 80/min for the deployment. With
  `CACHE_BACKEND=redis` the limiter uses `RedisRateLimiter` (its sync client
  runs in a worker thread), so every worker and replica shares one window; it
  falls back to the in-process window when Redis is unreachable.
- The limiter is built on first use; `reset_llm_rate_limiter()` rebuilds it
  after a runtime settings change.

### Redis Rate Limiter

Using Redis for multi-instance applications (sliding window). It falls back to
`InMemoryRateLimiter` automatically when Redis is unavailable:

```python
from baselith.core.resilience import RateLimiter, RedisRateLimiter

# Reads the Redis URL from baselith.core.config when redis_url is omitted
limiter = RateLimiter(limit=1000, window=60, backend=RedisRateLimiter())

# Atomic sliding window via a registered Lua script
```

| Algorithm          | Backend               | Description                      |
| ------------------ | --------------------- | -------------------------------- |
| **Sliding Window** | `InMemoryRateLimiter` | Per-key bucket, single-process   |
| **Sliding Window** | `RedisRateLimiter`    | Atomic sorted sets + Lua scripts |

---

## Retry

Automatically retries failed operations. `retry` is a keyword-argument decorator —
every argument is optional and falls back to the resilience config when omitted. It
auto-detects coroutine functions and wraps them accordingly:

```python
from baselith.core.resilience import retry

@retry(
    max_attempts=3,
    base_delay=1.0,
    max_delay=30.0,
    exponential_base=2.0,
    jitter=True,
)
async def unreliable_operation():
    return await call_flaky_service()
```

### Backoff Strategies

Delay grows as `base_delay * exponential_base ** (attempt - 1)`, capped at `max_delay`,
with optional jitter:

```mermaid
graph LR
    Fail1[Attempt 1] --> Wait1[1s]
    Wait1 --> Fail2[Attempt 2]
    Fail2 --> Wait2[2s]
    Wait2 --> Fail3[Attempt 3]
    Fail3 --> Wait3[4s]
    Wait3 --> Success[Attempt 4]
```

### Server-requested delay (`Retry-After`)

When the failing service told us *how long* to wait, that instruction beats the
local curve: retrying before the window re-sends into a closed door and, with
many providers, extends the throttle. The retry wrapper therefore checks the
raised exception for a `retry_after` attribute before computing a backoff:

- present and a positive number → the delay is `min(retry_after, max_delay)`,
  and **jitter is not applied** — an explicit server instruction is not an
  estimate to spread out;
- absent, non-numeric, or `<= 0` → the exponential curve above, jitter included.

The lookup (`_server_requested_delay`) is deliberately **duck-typed**: it reads a
plain attribute rather than importing an exception class, so `baselith/core/resilience`
stays free of any dependency on the LLM stack and *any* error type can opt in by
exposing the same attribute:

```python
from baselith.core.resilience import retry


class ThrottledError(Exception):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@retry(max_attempts=3, base_delay=1.0, max_delay=30.0)
async def call_quota_limited_api():
    # Raising ThrottledError("429", retry_after=8.0) makes the next attempt
    # wait 8s exactly, instead of the 1s/2s curve.
    return await client.post(...)
```

The in-tree producer of that attribute is
`baselith.core.services.llm.exceptions.RateLimitError`, which the LLM service populates
from the provider's RFC 9110 `Retry-After` header — see
[Services › Retry & Circuit-Breaker Layering](services.md#retry-circuit-breaker-layering).

!!! note "Both wrappers, one implementation"
    The sync and async wrappers share a single `_next_delay` helper, so
    `Retry-After` behaves identically whichever one `@retry` picks. Keeping two
    copies of the delay computation is exactly what once let this support land
    on the async path alone.

### Selective Retry

Restrict which exceptions trigger a retry with `retryable_exceptions` (defaults to
`(Exception,)`):

```python
from baselith.core.resilience import retry

@retry(
    max_attempts=3,
    retryable_exceptions=(ConnectionError, TimeoutError),
)
async def api_call():
    return await client.post(...)
```

### Timeout

`baselith.core.resilience` also exports a `timeout` decorator for async functions (raises
`baselith.core.resilience.TimeoutError` after `seconds`):

```python
from baselith.core.resilience import timeout, TimeoutError

@timeout(5.0)
async def slow_operation():
    await asyncio.sleep(10)  # raises TimeoutError
```

---

## Bulkhead

!!! note "Library API — not wired by default"
    Nothing in the framework wraps a call in a `Bulkhead`: no request path, LLM
    call, tool call or provider is concurrency-limited by it, and
    `RESILIENCE_BULKHEAD_MAX_CONCURRENT` changes nothing until your own code
    builds a `Bulkhead()` without an explicit limit. How many calls a dependency
    can take at once is a property of that dependency, so the limit is chosen
    where the dependency is called, not by a framework-wide default.

Isolates resources to prevent one component from overloading others by capping the
number of concurrent in-flight operations. `Bulkhead(max_concurrent=None, name="default")`
is used **directly as a decorator** (it only supports async functions). A limit
below 1 raises `ValueError`: a semaphore of zero would admit nothing and every
call would wait forever.

```python
from baselith.core.resilience import Bulkhead

# Limit concurrency to 10 (defaults to bulkhead_max_concurrent from config when omitted)
llm_bulkhead = Bulkhead(max_concurrent=10, name="llm")

@llm_bulkhead
async def call_llm(prompt):
    return await llm.generate(prompt)
```

Inspect remaining capacity via the `available` property:

```python
cpu_bulkhead = Bulkhead(max_concurrent=4, name="cpu-intensive")

@cpu_bulkhead
async def heavy_computation():
    return await asyncio.to_thread(compute_embeddings)

print(cpu_bulkhead.available)  # slots currently free
```

---

## Combining Patterns

Patterns combine effectively:

```python
from baselith.core.resilience import (
    CircuitBreaker,
    retry,
    Bulkhead,
    get_api_limiter,
)

# Setup
cb = CircuitBreaker(name="external", fail_max=5)
bulkhead = Bulkhead(max_concurrent=10, name="external")
limiter = get_api_limiter()

@cb
@retry(max_attempts=3)
@bulkhead
async def resilient_call(user_id: str):
    result = limiter.check(user_id)
    if not result.allowed:
        raise RuntimeError("rate limit exceeded")

    return await external_service.call()
```

### Recommended Order

```text
1. Rate Limiter (filters excessive requests)
2. Circuit Breaker (avoids calls to down services)
3. Bulkhead (limits concurrency)
4. Retry (retries transient failures)
```

---

## Graceful Shutdown

Clean shutdown management:

```python
from baselith.core.resilience import GracefulShutdown

shutdown = GracefulShutdown(timeout=30)  # max seconds for all callbacks

# Register cleanup handlers (sync or async) — run in reverse (LIFO) order
shutdown.register(close_database)
shutdown.register(flush_queues)
shutdown.register(close_connections)

# Install SIGTERM/SIGINT handlers and block until a signal arrives,
# then run the registered callbacks.
shutdown.install_handlers()
await shutdown.wait_for_shutdown()
```

A process-wide singleton is available via `get_shutdown_handler()`.

A signal that arrives *before* `wait_for_shutdown()` is called is not lost:
the handler flags the shutdown, and the next `wait_for_shutdown()` returns at
once and runs the callbacks. (Before 1.0 such a signal left the wait blocked
forever, with every later signal ignored as "already shutting down".)

!!! note "Library helper — not wired into the FastAPI runtime"
    `GracefulShutdown` is not part of the API server's shutdown path: the
    app's real teardown is the FastAPI lifespan plus uvicorn's
    `--timeout-graceful-shutdown`. Use this class for standalone
    scripts/workers that own their signal handling.

---

## Distributed Lock

In-memory coordination (e.g. `baselith.core.cache.single_flight`) only protects a single
process. Across multiple replicas — the normal production topology — periodic
triggers, cron jobs, and run-once startup tasks would otherwise fire on **every**
pod. `DistributedLock` is a Redis-backed mutex that guarantees exactly one
replica runs such work.

```python
from baselith.core.resilience import get_distributed_lock, LockNotAcquired

# Guard a periodic trigger so only one replica enqueues the job.
lock = get_distributed_lock("nightly-reindex", ttl_ms=60_000)
try:
    async with lock.guard(timeout=0):      # non-blocking: skip if another pod holds it
        enqueue_task(reindex_all)
except LockNotAcquired:
    pass                                    # another replica is handling it
```

For long critical sections, enable the watchdog so the TTL is extended while the
work runs (a crash still releases the lock within one TTL):

```python
lock = get_distributed_lock("migration", ttl_ms=30_000, auto_renew=True)
async with lock:                            # blocks until acquired; auto-releases
    await run_long_migration()
```

Correctness guarantees:

- **Mutual exclusion** — `SET key token NX PX ttl`; the TTL prevents deadlock if
  a holder crashes.
- **Safe release** — a compare-and-delete Lua script only deletes the key if the
  caller still owns the unique token, so an expired-then-reacquired lock is never
  released by the previous holder.
- **Auto-renew** — optional watchdog extends the TTL at ~⅓ of `ttl_ms`.
- **Cancellation-safe release** — a caller cancelled while `release()` stops
  the watchdog still deletes the key first, then gets its `CancelledError`;
  the cancellation is deferred, never swallowed, and the lock is never stranded.

`DistributedLock` is covered by the core strict-typing ratchet
(`scripts/check_core_strict_typing.py`, which checks the whole `baselith.core.resilience`
package under strict mypy flags).

---

## Configuration

```python
from baselith.core.config import get_resilience_config

config = get_resilience_config()

# Circuit Breaker
print(config.cb_fail_max)             # 5
print(config.cb_reset_timeout)        # 60

# Retry
print(config.retry_max_attempts)      # 3
print(config.retry_base_delay)        # 1.0
```

All resilience settings share the `RESILIENCE_` env prefix
(`baselith/core/config/resilience.py`):

```env title=".env"
# Circuit Breaker
RESILIENCE_CB_FAIL_MAX=5
RESILIENCE_CB_RESET_TIMEOUT=60
RESILIENCE_CB_HALF_OPEN_MAX=1

# Retry
RESILIENCE_RETRY_MAX_ATTEMPTS=3
RESILIENCE_RETRY_BASE_DELAY=1.0
RESILIENCE_RETRY_MAX_DELAY=60.0
RESILIENCE_RETRY_EXPONENTIAL_BASE=2.0
RESILIENCE_RETRY_JITTER=true

# Bulkhead (read only by Bulkhead() built without max_concurrent; nothing in the framework builds one)
RESILIENCE_BULKHEAD_MAX_CONCURRENT=10
```

---

## Production Usage

BaselithCore uses these resilience patterns natively in its core providers to ensure production stability:

- **LLM Providers**: the OpenAI, Anthropic and Gemini providers wrap each call in a named circuit breaker (`get_circuit_breaker("openai_provider")`, `"anthropic_provider"`, `"gemini_provider"`); `LLMService._generate_with_retry` and the structured-output path add `@retry` on top, and the fallback runtime skips any provider whose breaker is `OPEN`.
- **VectorStore**: the Qdrant provider stacks `@get_circuit_breaker("vectorstore")` with `@retry(max_attempts=3, exponential_base=2.0)` on its operations.
- **Database**: the feedback and documents DAOs (`baselith/core/db/feedback.py`, `baselith/core/db/documents.py`) and `TenantService` (`baselith/core/services/tenant/service.py`) wrap their queries in `@retry(max_attempts=3, base_delay=0.5, exponential_base=2.0)`.

---

## Metrics and Monitoring

The module keeps no collectors of its own, and none of the `mas_*` series in
`baselith/core/observability/metrics.py` describe retries, rate limiters or
bulkheads. Circuit-breaker state is available programmatically —
`CircuitBreaker.get_stats()` for one breaker (`name`, `state`, `failures`,
`total_failures`, `successes`, `fail_max`, `reset_timeout`) and
`all_circuit_breaker_stats()` for every registered breaker (see
[Monitoring](#monitoring)) — and the registered breakers are exported to
Prometheus:

| Series | Meaning |
| --- | --- |
| `baselith_circuit_breaker_state{breaker}` | `0` closed, `1` half-open, `2` open |

`breaker` is the name passed to `get_circuit_breaker` (`anthropic_provider`,
`gemini_provider`, `vectorstore`, `tool_ledger`, `connector.<name>` for each
configured connector): a fixed set of names, never a tenant, user or run id. A
breaker built directly with `CircuitBreaker(...)` is not in the registry and is
not exported.

The value is computed when `/metrics` is scraped: a breaker whose
`reset_timeout` has passed reads `1` (half-open), as it would to the next
caller, and nothing runs between scrapes. It is not served under
`PROMETHEUS_MULTIPROC_DIR` — see
[Observability](observability-module.md#runtime-state-gauges). The LLM fallback
runtime reads `breaker.state` directly to skip providers whose circuit is
`OPEN`.

---

## Best Practices

!!! tip "Circuit Breaker"
    - Use low thresholds for critical services
    - Always implement a fallback
    - Monitor circuit state

!!! tip "Rate Limiting"
    - Use Redis for distributed environments
    - Implement per-tenant rate limits
    - Return `Retry-After` header

!!! tip "Retry"
    - Use exponential backoff with jitter
    - Do not retry unrecoverable errors (4xx)
    - Set reasonable timeouts
