# Lifecycle Management

The `baselith/core/lifecycle/` module provides deterministic startup/shutdown hooks and a mixin pattern for components that need managed lifecycle phases.

## Module Structure

```yaml
baselith/core/lifecycle/
├── protocols.py      # AgentLifecycle, AgentHooks, AgentState, HealthStatus
├── mixins.py         # LifecycleMixin — startup()/shutdown() template methods
├── deterministic.py  # apply_deterministic_mode() + get_llm_override_kwargs()
├── role.py           # process_role(): API, queue worker or neither
├── drain.py          # drain signal: wait_for_drain() for long-lived streams at shutdown
└── errors.py         # BaseFrameworkError + LifecycleError/AgentError/... and FrameworkErrorCode
```

---

## LifecycleMixin

Base class for any component that requires explicit initialization and
teardown. It implements the public `startup()` / `shutdown()` template
methods, which manage an `AgentState` machine and call the override hooks
`_do_startup()` / `_do_shutdown()`. `AgentState` (`baselith/core/lifecycle/protocols.py`)
has nine values — `UNINITIALIZED`, `STARTING`, `READY`, `RUNNING`, `PAUSED`,
`STOPPING`, `STOPPED`, `ERROR`, `RECOVERING` — and the mixin drives them as
follows:

- `startup()` runs only from `UNINITIALIZED`, `STOPPED` or `ERROR` (otherwise
  it logs a warning and returns): `→ STARTING → READY`, or `→ ERROR` when
  `_do_startup()` raises.
- `shutdown()`: `→ STOPPING → STOPPED` (a failing `_do_shutdown()` is logged
  and the transition still completes).
- `pause()` moves `RUNNING → PAUSED`, `resume()` moves `PAUSED → RUNNING`.
  Nothing in the mixin moves `READY → RUNNING` — a subclass that wants the
  pause/resume pair must enter `RUNNING` itself via the mixin's
  `_transition_state()`.
- `health_check()` reports healthy in `READY`, `RUNNING` and `PAUSED`, and
  unhealthy in `ERROR`. `RECOVERING` is declared but never entered by the
  mixin.

```python
from baselith.core.lifecycle.mixins import LifecycleMixin

class MyService(LifecycleMixin):

    async def _do_startup(self) -> None:
        """Override hook — called by startup() once on initialization."""
        self._connection = await connect_to_db()

    async def _do_shutdown(self) -> None:
        """Override hook — called by shutdown() once on teardown."""
        await self._connection.close()

# Usage
svc = MyService()
await svc.startup()    # transitions to READY, runs _do_startup
# ... use service ...
await svc.shutdown()   # transitions to STOPPED, runs _do_shutdown
```

Additional override hooks are available: `_do_reset()` and
`_do_health_check()`. The mixin also exposes `state`, `hooks`,
`health_check()`, `reset()`, `pause()`, and `resume()`. There is no async
context-manager support — call `startup()`/`shutdown()` explicitly.

!!! note "No start()/stop() aliases"
    The public methods are `startup()` and `shutdown()`. There are no
    `start()`/`stop()` methods, and the override hooks are `_do_startup` /
    `_do_shutdown` (not `_on_start` / `_on_stop`).

---

## Process role

Plugins are started in the API and, for an [agent run](task-queue.md#what-a-worker-sets-up),
in the process of a queue job. `process_role()` tells the code which of the two it is in:

```python
from baselith.core.lifecycle import ProcessRole, process_role

if process_role() is not ProcessRole.WORKER:
    start_the_only_poller()
```

`ProcessRole.API` and `ProcessRole.WORKER` are declared by whatever starts the process;
a script, the CLI or a test is `ProcessRole.OTHER`.

---

## Deterministic Mode

`baselith/core/lifecycle/deterministic.py` provides reproducibility helpers, gated on
`deterministic_mode` (`CORE_DETERMINISTIC_MODE`) in the core config. They are
plain module functions — there is no startup-ordering manager here.

```python
from baselith.core.lifecycle.deterministic import (
    apply_deterministic_mode,
    get_llm_override_kwargs,
)

# Seed random / numpy (no-op unless deterministic_mode is on).
# Called once by the application lifespan at startup.
apply_deterministic_mode(seed=42)

# LLM kwargs that pin sampling when deterministic_mode is on, else {}
overrides = get_llm_override_kwargs("openai")
# -> {"temperature": 0.0, "seed": <random_seed>, "top_p": 1.0} when enabled
# -> {"temperature": 0.0} for "anthropic" (no seed parameter in its API)
```

`LLMService` merges `get_llm_override_kwargs(<configured provider>)` into
every generation path — plain text (`generate_response`), structured / native
tool calling (`generate`), the message API the agent loop runs on
(`generate_messages`), token streaming (`generate_response_stream`) and event
streaming (`generate_stream_events`). The override wins over a
caller-supplied `temperature`.

When `deterministic_mode` is disabled, `apply_deterministic_mode()` returns
without changing anything and `get_llm_override_kwargs()` returns `{}`.

!!! note "What deterministic mode does not cover"
    - **Hash randomization.** `PYTHONHASHSEED` is read once when the
      interpreter starts; set it in the process environment before launch
      if set/dict iteration order must be reproducible.
    - **Caches.** Response, semantic and retrieval caches stay as configured;
      disable them explicitly for a clean replay.
    - **Provider-side nondeterminism.** `seed` is best-effort on the providers
      that accept it, and a fallback-chain stage receives the pin computed for
      the primary provider.

---

## Lifecycle Errors

`baselith/core/lifecycle/errors.py` defines the framework error hierarchy. All errors
derive from `BaseFrameworkError`, which carries a `code`
(`FrameworkErrorCode`), an optional `context` dict, a `recoverable` flag, and
a `to_dict()` serializer for logging/API responses.

| Class | Purpose |
|-------|---------|
| `BaseFrameworkError` | Base for all framework errors |
| `LifecycleError` | Lifecycle/startup/shutdown failures (e.g. `_do_startup` raised) |
| `AgentError` | Errors during agent execution |
| `RecoverableError` | Expected, retryable failures (`recoverable=True`) |
| `FatalError` | Critical, non-recoverable failures |

`startup()` wraps any `_do_startup()` exception in a `LifecycleError` with
code `FrameworkErrorCode.LIFECYCLE_START_FAILED` and re-raises it.

```python
from baselith.core.lifecycle.errors import LifecycleError, FrameworkErrorCode

try:
    await svc.startup()
except LifecycleError as exc:
    print(exc.code)        # FrameworkErrorCode.LIFECYCLE_START_FAILED
    print(exc.to_dict())   # serializable error payload
```

---

## Lazy Resource Initialization

To optimize startup time and memory footprint, the framework supports **Lazy Resource Initialization**. Instead of starting all core services (PostgreSQL, Redis, Vector Database, LLM providers) at once, the system analyzes the requirements of enabled plugins:

1. **Requirement Analysis**: `ResourceAnalyzer` (`baselith/core/plugins/resource_analyzer.py`) performs static analysis of plugin code to identify dependencies on core resources — the `ResourceType` values `llm`, `vectorstore`, `graph`, `postgres`, `redis`, `memory`, `evaluation`, `evolution`.
2. **On-Demand Factory Registration**: the API lifespan registers one async initializer per required resource from `baselith/core/bootstrap/lazy_init.py` (`RESOURCE_FACTORIES`: `initialize_postgres`, `initialize_vectorstore`, `initialize_llm`, `initialize_graph`, `initialize_redis`, `initialize_memory`, `initialize_hierarchical_memory`, `initialize_evaluation`, `initialize_evolution`) into the `LazyServiceRegistry` (`baselith/core/di/lazy_registry.py`, `get_lazy_registry()`) via `register_factory(resource, factory)`. This is a separate registry from the plain DI container in `baselith/core/di/container.py` — `ServiceRegistry.register(interface, implementation)` and `DependencyContainer.register(interface, factory, lifetime)` carry no lazy semantics.
3. **Just-In-Time Startup**: `await get_lazy_registry().get_or_create("postgres")` runs the factory at most once (async- and thread-safe), caches the instance, and hands it back on every later call; `shutdown_all()` tears the initialized ones down during lifespan shutdown.

This mechanism ensures that a "headless" core or a core with minimal plugins remains extremely lightweight.

---

## FastAPI Integration

Nothing in `baselith/core/` calls `LifecycleMixin.startup()` for you. The API lifespan
(`baselith/core/api/lifespan.py`) drives the **plugin interface** — the loader calls
`plugin.initialize(config)` when a plugin is loaded and the lifespan calls
`plugin.shutdown()` on teardown — plus the lazy registry's `shutdown_all()`.
A `LifecycleMixin` component is started and stopped by whoever owns it. In
your own application, wire it into the lifespan explicitly:

```python
from contextlib import asynccontextmanager
from fastapi import FastAPI

@asynccontextmanager
async def lifespan(app: FastAPI):
    await my_service.startup()   # transitions component to READY
    yield
    await my_service.shutdown()  # transitions component to STOPPED

app = FastAPI(lifespan=lifespan)
```

!!! tip "Plugin-owned components"
    A plugin that owns a `LifecycleMixin` subclass must `await` its
    `startup()` itself — typically lazily, on first use — and call its
    `shutdown()` from the plugin's own `shutdown()`, before calling
    `super().shutdown()`.

## Draining long-lived streams

A graceful shutdown waits for every open connection to finish before the
lifespan teardown runs. A stream that only ends when the *client* leaves — an
SSE feed, a WebSocket subscription — never finishes on its own, so the server
waits out `--timeout-graceful-shutdown` and then cancels it, logging
`Cancel N running task(s), timeout graceful shutdown exceeded` on every
restart. The lifespan teardown cannot help: it runs after the connections
are gone.

`baselith.core.lifecycle.drain` is the moment in between. The application lifespan
calls `install_drain_signal_hook()` at startup, which chains a handler in
front of the ASGI server's SIGTERM/SIGINT handlers, so the first stop signal
marks the process as draining **before** the server starts waiting. A stream
awaits `wait_for_drain()` alongside its own work and returns:

```python
import asyncio
from baselith.core.lifecycle import wait_for_drain

async def feed(queue: asyncio.Queue[str]):
    drained = asyncio.ensure_future(wait_for_drain())
    try:
        while True:
            getter = asyncio.ensure_future(queue.get())
            done, _ = await asyncio.wait(
                {getter, drained}, timeout=20, return_when=asyncio.FIRST_COMPLETED
            )
            if getter not in done:
                getter.cancel()
                if drained in done:
                    return          # the server is stopping: end the stream
                yield ": ping\n\n"  # idle keepalive
                continue
            yield f"data: {getter.result()}\n\n"
    finally:
        drained.cancel()
```

Measured with uvicorn (`--timeout-graceful-shutdown 8`, one open SSE
client, SIGTERM): without the hook the shutdown took 8.1 s and logged the
cancellation; with it, 0.1 s and no error — also under `--workers`. An
`EventSource` reconnects by itself to whichever worker comes up next.
The MCP Streamable HTTP stream (`baselith.core.mcp.sse.SSEStream`) is the core's own
consumer: it flushes what is already queued and ends on the drain signal.
`is_draining()` is the synchronous half: `GET /health/ready` answers 503
`draining` as soon as it is true, so the load balancer stops sending new
requests to a process that is closing.
`is_draining()` answers the same question synchronously, and
`mark_draining()` is safe from any thread — including from the signal handler
itself: the module lock is re-entrant (`threading.RLock`), because a stop
signal can arrive while the same thread already holds it, and a plain lock
would deadlock the shutdown. The hook is a no-op off the main
thread (e.g. under a test client), and installs once.
