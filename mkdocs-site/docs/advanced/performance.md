---
title: Performance
description: Optimization and caching
---

Performance is critical in BaselithCore where every request can involve multiple LLM calls, vector searches, and database accesses. This guide helps you identify bottlenecks and optimize the system.

!!! warning "Premature Optimization"
    **Do not optimize prematurely**. Measure first, then optimize. Premature optimization is the root of all evil (D. Knuth). Use observability tools to identify real bottlenecks.

---

## When to Optimize

Optimize when:

| Symptom         | Typical Threshold | Action                                   |
| --------------- | ----------------- | ---------------------------------------- |
| Request latency | > 3 seconds       | Profile and identify bottleneck          |
| High CPU usage  | > 80% sustained   | Scale horizontally or optimize code      |
| High memory     | > 85%             | Look for memory leaks, reduce cache size |
| Cache miss rate | > 40%             | Review caching strategy                  |
| Error rate      | > 1%              | Prioritize debugging over performance    |

**Before optimizing**, ensure you have:

1. Baseline metrics (see [Observability](observability.md))
2. Clear bottleneck identification
3. Measurable goal (e.g., "reduce p95 from 3s to 1s")

---

## Lazy Loading

The framework implements lazy loading to minimize startup time and memory usage.

### Plugin Loading

Plugins are **discovered** at startup in lazy-import mode (manifest metadata
only, no module import). What happens next depends on `PLUGIN_AUTO_LOAD`
(`baselith/core/api/lifespan.py`):

- `PLUGIN_AUTO_LOAD=true` (the default): every plugin that
  `configs/plugins.yaml` enables — listed without `enabled: false`, or every
  plugin when there is no config file — is **activated during startup**, so its routers and
  handlers are mounted before the first request lands. Plugins left disabled in
  the config stay discovered-but-unloaded and cost nothing until an admin
  enables them at runtime through the admin plugin API
  (`POST /api/plugins/{plugin_name}/enable`, `baselith/core/plugins/api.py`).
- `PLUGIN_AUTO_LOAD=false`: startup stops at discovery. Every plugin endpoint is
  404 until the plugin is enabled through that same admin call — faster boot,
  but the activation cost moves to the first operator action instead of
  disappearing.

**Configuration:**

```env
# Automatically discover/load plugins on startup (PluginConfig.auto_load)
PLUGIN_AUTO_LOAD=true   # Default: true

# Disable the plugin system entirely (PluginConfig.enabled)
PLUGIN_ENABLED=true     # Default: true
```

### Service Lazy Loading

Heavy services (LLM clients, DB connections) are initialized on-demand via the
`LazyServiceRegistry` (`baselith/core/di/lazy_registry.py`). See
[Lazy Loading](lazy-loading.md) for the full reference.

```python
from baselith.core.di import get_lazy_registry

registry = get_lazy_registry()

# Factories are registered under string keys — "postgres", "vectorstore", "llm",
# "graph", "redis", "memory", "hierarchical_memory", "evaluation", "evolution"
# (RESOURCE_FACTORIES in baselith/core/bootstrap/lazy_init.py). The API lifespan registers
# the ones the installed plugins declare; get_or_create() raises KeyError for a
# key without a factory. The resource is created ONLY on first access, then memoized.
llm = await registry.get_or_create("llm")
```

**Benefits:**

- Fast application startup
- Resources allocated only when needed
- Easy circular dependency management

---

## Caching

Caching is the most effective tool for improving performance. The framework offers multiple strategies.

### In-process Cache (`TTLCache`)

`TTLCache` (`baselith/core/cache/local_cache.py`) is an async-safe, in-memory LRU cache
with a per-instance TTL:

```python
from baselith.core.cache import TTLCache

# ttl is in seconds and maxsize bounds memory; both fall back to CacheConfig
# (ttl_default=300.0, maxsize_default=256) when omitted. metrics_name labels
# this instance in the cache metrics collector (default "ttl_cache").
cache: TTLCache[str, dict] = TTLCache(maxsize=1000, ttl=300, metrics_name="user_profiles")

# Set / get (get returns None on miss or expiry)
await cache.set("user:123:profile", user_data)
cached_data = await cache.get("user:123:profile")

if cached_data is None:
    # Cache miss: load from database
    cached_data = await db.get_user(123)
    await cache.set("user:123:profile", cached_data)
```

### Redis Cache (`RedisTTLCache`)

`RedisTTLCache` (`baselith/core/cache/redis_cache.py`) shares the same `get`/`set`
interface, backed by Redis. The TTL and key prefix are configured on the
instance, not per call:

```python
from baselith.core.cache import RedisTTLCache, create_redis_client
from baselith.core.config.cache import get_redis_cache_config

# The URL is required; pools are shared per (url, decode_responses) pair
client = create_redis_client(get_redis_cache_config().url)  # CACHE_REDIS_URL
cache: RedisTTLCache[str, dict] = RedisTTLCache(
    client,
    prefix="api",
    default_ttl=60,  # seconds
)

await cache.set("foo:42", result)
result = await cache.get("foo:42")  # None on miss
```

!!! note "No decorator helpers"
    There are no `Cache`, `@cached`, or `@multilevel_cached` helpers. Use the
    `TTLCache` / `RedisTTLCache` classes directly (both implement
    `get`/`set`/`get_many`/`set_many`/`delete`/`clear`).

### LLM Response Caching (`SemanticLLMCache`)

LLM responses are expensive (time and money). `SemanticLLMCache`
(`baselith/core/cache/semantic_cache.py`) caches responses by semantic similarity of the
prompt and is **tenant-partitioned** (keyed by `get_current_tenant_id()`):

```python
from baselith.core.cache import SemanticLLMCache

llm_cache = SemanticLLMCache()

# Look up a cached response for a semantically-similar prompt
cached = await llm_cache.get("Explain photosynthesis")
if cached is None:
    cached = await llm.generate_response(prompt="Explain photosynthesis")
    await llm_cache.set("Explain photosynthesis", cached)
```

!!! tip "When to Cache LLM"
    - ✅ Knowledge base queries (stable answers)
    - ✅ Translations (same input → same output)
    - ❌ Conversational chat (context-dependent)
    - ❌ Creative generation (variability desired)

---

## Connection Pooling

Database connections are expensive resources. Pooling reuses them.

### PostgreSQL

```env
# Pool configuration in .env (see baselith/core/config/storage.py)
DB_POOL_MIN_SIZE=1     # Minimum pooled connections (psycopg_pool)
DB_POOL_MAX_SIZE=20    # Maximum pooled connections
DB_POOL_TIMEOUT=30     # Seconds to wait for a free connection
```

**Tuning:**

- `DB_POOL_MAX_SIZE`: ~2-4 connections per CPU core
- Keep `DB_POOL_MIN_SIZE` low so idle workers do not hold connections
- Monitor connection wait time to see if a larger pool is needed

### Redis

Redis connection pooling is configured through the connection URLs rather than
discrete pool-size env vars:

```env
CACHE_REDIS_URL=redis://localhost:6379/1   # General cache (RedisTTLCache)
QUEUE_REDIS_URL=redis://localhost:6379/2   # Task queue
GRAPH_DB_URL=redis://localhost:6379        # Graph memory backend
```

---

## LLM Optimization

LLM calls are often the biggest bottleneck. Strategies to reduce latency and costs:

### 1. Choose the Right Model

| Task                  | Recommended Model                 | Typical Latency |
| --------------------- | --------------------------------- | --------------- |
| Intent classification | Small model (GPT-3.5, Mistral 7B) | 200-500ms       |
| Complex generation    | Large model (GPT-4, Claude 3)     | 2-10s           |
| Embedding             | text-embedding-3-small            | 50-100ms        |

```python
from baselith.core.services.llm import get_llm_service

llm = get_llm_service()

# get_llm_service() returns the shared service; choose the model per call
fast = await llm.generate_response(prompt=text, model="gpt-3.5-turbo")   # classification
smart = await llm.generate_response(prompt=text, model="gpt-4")          # complex reasoning
```

### 2. Batch Requests

When possible, group requests:

```python
# ❌ Slow: 10 sequential calls
for doc in documents:
    embedding = await embed(doc)

# ✅ Fast: 1 batch call
embeddings = await embed_batch(documents)  # 5-10x faster
```

### 3. Streaming for UX

Use streaming for long responses. User sees first tokens immediately:

```python
from baselith.core.services.llm import get_llm_service

llm = get_llm_service()

# generate_response_stream(prompt, model=None, system_prompt=None, ...)
async for chunk in llm.generate_response_stream("Explain relativity"):
    yield chunk  # Send immediately to client
```

### 4. Limit Context Window

More context = more processing time:

```python
from baselith.core.memory import AgentMemory

memory = AgentMemory()

# Build a token-bounded context string from working memory.
# Context folding (if configured) compresses older items automatically.
context = await memory.get_context_async(max_tokens=4000)
```

---

## Time to first token

Where a streamed chat turn spends its time before the first visible byte, and what
moves it. Numbers are from a synthetic run with every dependency faked (so they
show the framework's own share, not a provider's):

| Stage | What it costs | What changed it |
|---|---|---|
| Output guard holdback | One window (`DEFAULT_HOLDBACK = 128` characters) before the first byte, by design: it is what keeps a pattern split across chunks from escaping redaction | The stride (64 more characters) now paces only the passes **after** the first emission; the first byte left after 193 characters of a 4-character-chunk stream and now leaves after 134 |
| Intent classification, then retrieval | In series: classifier latency + query embedding + vector search | `CHAT_SPECULATIVE_RETRIEVAL=true` overlaps them; default off. A 300 ms classifier with a 150 ms search gave a first chunk after 452 ms without it and 302 ms with it (instant everything else) |
| Memory recall | An embedding and a search ahead of the first token when `CHAT_LONG_TERM_MEMORY_ENABLED` is on | Skipped for handlers that declare `consumes_memory_context = False` (the built-in retrieval handlers); other handlers recall as before |
| Provider prefill | Grows with the prompt | Re-ranking off no longer sends `CHAT_INITIAL_SEARCH_K` (20) chunks: the prompt of a 5-chunk turn of 1,000-character chunks went from 21,800 to 5,470 characters. Anthropic prompt-cache breakpoints on the conversation prefix (see [Prompt-cache breakpoints](../core-modules/services.md#prompt-cache-breakpoints-on-the-text-path)) let later turns of a conversation read the history prefix from the provider's cache once it is long enough to cache (not measured here: it needs a real provider) |

Related costs that are not first-token latency:

- **Output moderation** (`BASELITH_MODERATION_OUTPUT`, opt-in) re-checks the stream
  every 512 characters with a sliding window of 1,024, so the bytes it sends grow
  linearly with the answer instead of with its square.
- **Typed agents on Anthropic** stream their text token by token
  (`generate_messages_stream`), as OpenAI and vLLM already did; before, the answer
  appeared in one piece when the turn ended.
- **The OpenAI text stream** publishes its metered usage, so cached prompt tokens
  are priced as cached rather than as fresh input.
- **The re-ranker** scores on the bounded inference pool, against the process-wide
  cross-encoder, instead of the shared default thread pool and a second copy of the weights.
- **The vector-search cache write** no longer sits on the request path.

---

## Profiling

When you need to understand where time goes, instrument spans with the tracer, or
measure from outside with the recipes under [Measuring](#measuring).

### Span-based timing

There is no built-in `@profile` decorator. Wrap hot paths in tracer spans (see
[Observability](observability.md)) to time them within a distributed trace:

```python
from baselith.core.observability import get_tracer

tracer = get_tracer("my-handler")

async def handle_request(request):
    with tracer.start_span("handle_request") as span:
        result = await process(request)
        span.set_attribute("result_count", len(result))
        return result
```

---

## Measuring

Every number in this guide should be reproducible, and every optimisation
falsifiable: a change that claims to be faster is measured before and after, with
a tool in the repository, offline. Pick the tool by the question:

| Question | Tool | Deterministic? |
| -------- | ---- | -------------- |
| What does importing an entry point cost? | `python -X importtime`, `python -m benchmarks.imports` | module counts: yes |
| How long does the app take to start, and what does it hold in memory? | `python -m benchmarks.startup` | modules, heavy SDKs: yes |
| What does one request cost, and how long until the first token? | `python -m benchmarks.http_bench` | counts: yes |
| Where does one request spend its time? | `python -m benchmarks.http_bench --profile CASE` | no |
| Where does a *running* container spend its time? | `py-spy` (optional) | no |
| Where does the memory go? | `memray` (optional) | no |
| Did a change make any of the above worse? | `python scripts/check_bench_budget.py` | yes |

Seconds depend on the machine and on what else it is doing; **counts do not**. So
the harness reports both and the budget gates only counts. Everything in
`benchmarks/` runs without Redis or Postgres and needs nothing that is not
already installed; the tools marked *optional* below are **not** project
dependencies (install them yourself, outside the lockfile).

### Cold start

```bash
# Which import is slow (CPython built-in; columns are self | cumulative, in µs)
python -X importtime -c "import baselith.core.api.factory" 2> imports.log
sort -t'|' -k2 -n imports.log | tail -20     # the most expensive cumulative imports

# Modules per entry point (factory, CLI, worker, config), and the heavy SDKs each loads
python -m benchmarks.imports

# Import, create_app(), the lifespan step by step, RSS at ready, SDKs held
python -m benchmarks.startup --pretty
python -m benchmarks.startup --provider openai   # a deployment whose default is OpenAI
```

`benchmarks.startup` boots the app in a fresh interpreter with
`POSTGRES_ENABLED=false`, an empty Redis URL and `APP_ENV=development`, then
reads back `import_factory_ms`, `create_app_ms`, `lifespan_ms`, `rss_mb`,
`threads`, `modules_at_ready` and `heavy_loaded`. Each lifespan step is listed
with its time and the number of modules it imported; the steps are found by
introspection, so a renamed step does not blind it. A deployment whose default
provider is Ollama must not hold `openai`, `anthropic`, `torch`, `transformers`
or `playwright` once it is ready - `tests/unit/test_import_cost.py` boots the app
and asserts it.

### A request, and what it costs

```bash
python -m benchmarks.http_bench               # JSON
python -m benchmarks.http_bench --markdown    # one table
python -m benchmarks.http_bench --counts      # deterministic counts only, ~2 s
```

The app is driven through its real ASGI stack after a real lifespan, with **no
socket**. `/v1/chat` and `/v1/chat/stream` run the real orchestrator and the real
OpenAI provider path against `benchmarks/fake_llm.py`, a stub server speaking the
OpenAI `chat/completions` protocol with a deterministic token count and
inter-token delay (`--tokens`, `--delay-ms`), so the framework is measured and not
a model. Redis is an in-process counting stand-in; the embedding model, the
reranker and vector search are in-memory stand-ins (a chat number says what the
framework costs around retrieval and generation, not what Qdrant or an embedding
model do).

Per case it reports latency (`p50_ms`, `p99_ms`), for the stream the time to
first token (`ttft_p50_ms`: the first SSE `data:` frame), `tokens_per_s_p50` and
total, and - the part that does not move with the machine - the **counts for one
steady-state request**:

| Count | What it is |
| ----- | ---------- |
| `log_records` | records that passed a logger's level check |
| `spans` | spans started on the core tracer and on OpenTelemetry's tracers (a disabled tracer still costs the call) |
| `redis_round_trips` / `redis_commands` | one command outside a pipeline, or one pipeline `execute`, is a round trip; a pipeline of three is one trip and three commands |
| `db_calls` | psycopg `execute` (zero when Postgres is off) |
| `audit_events` | events fanned out by the audit logger |
| `thread_hops` | work handed to another thread (`run_in_executor`, `asyncio.to_thread`, `anyio.to_thread`) |
| `llm_calls` | requests the stub served for one chat turn |
| `modules_imported` | modules imported while serving it (0 in steady state; `first_request` is what the first user pays) |

`redis_callers` lists, per request, which command each project line issued - the
shortest path from "this request costs 6 round trips" to the line that spends
them.

### One request, one call tree

```bash
pip install pyinstrument    # optional; without it the standard-library cProfile is used
python -m benchmarks.http_bench --profile authed --no-chat
python -m benchmarks.http_bench --profile chat
```

`--profile CASE` runs 200 requests of one case under `pyinstrument` (a sampling
profiler that follows `await`, so the tree reads as the request's own path) or,
when it is not installed, `cProfile`, and prints the report. For code that is not
a request, `python -X importtime` (above) and `python -m cProfile -s cumulative`
are the standard-library baseline.

### A running container: `py-spy`

```bash
# optional; not a project dependency. The image is non-root and read-only, so
# attach from a sidecar that shares its PID namespace and may ptrace.
docker run --rm -it --pid=container:baselith-api --cap-add SYS_PTRACE python:3.12-slim \
  sh -c "pip install py-spy && py-spy dump --pid 1"                 # every thread's stack, now
docker run --rm -it --pid=container:baselith-api --cap-add SYS_PTRACE python:3.12-slim \
  sh -c "pip install py-spy && py-spy top --pid 1"                  # live, like top
```

`dump` answers "what is it stuck on" in one shot; `record -o profile.svg --pid 1
--duration 30` produces a flame graph (mount a volume to get it out). On
Kubernetes use an ephemeral debug container that shares the target's process
namespace and has `SYS_PTRACE`. `py-spy` samples from outside, so it does not
slow the process and sees the event loop thread and the worker threads alike.

### Memory

```bash
python -m benchmarks.startup | grep rss_mb          # RSS at ready (standard library only)
pip install memray                                  # optional; not a project dependency
python -m memray run -o imports.bin -c "import baselith.core.api.factory"
python -m memray stats imports.bin                  # allocations by size and call site
python -m memray flamegraph imports.bin             # imports.bin.html
python -m memray run -o serve.bin -m benchmarks.serve --port 8000   # drive it, then Ctrl-C
```

RSS at ready is the number to watch for cold-start regressions: it moves by tens
of MiB when a provider SDK is imported that no request needs. The scheduled
smoke run uploads the live backend's RSS before and after the load (`perf_rss.txt`)
next to the cold-start probe (`perf_startup.json`).

### The bench budget ratchet

`scripts/check_bench_budget.py` (pre-push hook `bench-budget`, ~3 s, offline)
measures the deterministic numbers above - modules imported by the factory, the
CLI, the worker and the config package; modules and heavy SDKs of a ready app;
and per request the counts for `health`, an API-key request, both 401 paths,
`chat`, `chat_cached` and `chat_stream` - and compares them with
`benchmarks/baseline.json`:

```bash
python scripts/check_bench_budget.py             # the gate
python scripts/check_bench_budget.py --report    # every metric against its baseline
python scripts/check_bench_budget.py --tighten   # lock in what shrank
python scripts/check_bench_budget.py --tree DIR  # measure another checkout (before/after)
```

- A count **above** its baseline fails. Headroom is zero: the counts are exact.
- A count **below** it passes and says so; run `--tighten` and commit the file,
  or the next regression has room to hide in the slack.
- A status code that changed fails: a count measured on a request that no longer
  succeeds means nothing. A baselined metric the harness stopped producing fails.
- There is **no flag that absorbs growth**. `--tighten` only lowers values (and
  adds metrics that are not baselined yet) and refuses to write while anything is
  over. Raising a number is a hand edit of `benchmarks/baseline.json` that a
  reviewer has to read - the same rule as `file-size-cap` and `exception-hygiene`.

When it fails, `--report` shows the metric and `http_bench`'s `redis_callers` /
`python -m benchmarks.startup --pretty` show who spends it. `test_import_cost.py`
keeps wider, per-statement module budgets (about 15% headroom) as a second net
that needs no baseline file.

---

## Typical Benchmarks

Reference performance for standard installation (4 CPU, 16GB RAM):

| Operation                | Typical Latency | Notes             |
| ------------------------ | --------------- | ----------------- |
| Health check             | < 5ms           | Network only      |
| Cache hit                | 1-2ms           | Local Redis       |
| Cache miss + DB          | 10-50ms         | Local PostgreSQL  |
| Embedding (short text)   | 50-100ms        | OpenAI API        |
| LLM completion (GPT-3.5) | 200-800ms       | Depends on tokens |
| LLM completion (GPT-4)   | 2-10s           | Depends on tokens |
| Vector search (10k docs) | 20-50ms         | Qdrant            |
| Vector search (1M docs)  | 100-300ms       | Qdrant with index |

---

## Startup cost

What a process pays before it serves, and what was taken out of it. Measured on
one laptop (macOS arm64, Python 3.12) with the Ollama default, the shipped
`browser_agent` plugin only, and PostgreSQL/Redis unreachable so the probes
fail fast; median of eight runs, other work on the machine, so read the ratios
rather than the milliseconds.

| | Before | After |
| --- | ---: | ---: |
| `run_startup_health_checks` | ~197 ms | ~45 ms |
| Lifespan startup, wall time | ~308 ms | ~150 ms |
| Modules loaded after the lifespan | 2,698 | 1,798 |
| Resident memory after the lifespan | ~153 MB | ~129 MB |
| Provider SDKs loaded after the lifespan | `openai`, `sentry_sdk` | none |
| Redis and LLM endpoints both unreachable (health checks) | 4.27 s | 2.11 s |

Where it came from:

- **The LLM preflight imported the OpenAI SDK on every boot**, whatever the
  provider: resolving a vLLM URL went through the provider module, which
  imports the SDK (~150–180 ms, ~850 modules, ~19 MB per process).
  `normalize_vllm_base_url` and `VLLM_NO_KEY` now live in
  `baselith.core.services.llm._vllm_url`, which the provider re-exports, so the
  public import path is unchanged. `tests/unit/core/api/test_startup_imports.py`
  runs a whole lifespan in a fresh interpreter and fails if an SDK is loaded.
- **`sentry_sdk` is imported only when `SENTRY_DSN` is set** (~36 ms, ~9 MB).
- **The health checks overlap.** PostgreSQL (warm and ping, RLS posture, schema
  revision), Redis (ping, eviction policy) and the LLM preflight are
  independent chains and run concurrently, so a degraded infrastructure costs
  the slowest timeout instead of their sum (with Redis and an LLM endpoint
  blackholed above: 4.27 s to 2.11 s; with every probe at its bound the
  sequential worst case is 10 + 10 + 5 + 5 s plus 2 s per LLM endpoint; the
  concurrent one is the longest chain, 20 s). The error a refused boot reports is
  unchanged — RLS posture, then schema revision, then LLM preflight.
- **`packaging.requirements`** is imported when a release with dependencies is
  verified, not at import (~4 ms of the factory import; the rest of the
  `packaging` cost is `packaging.specifiers`, still imported by
  `plugin_updates/system.py`).

What did **not** move: importing `baselith.core.api.factory` still takes
~430 ms and ~1,480 modules. The largest single item left in it is
`baselith.core.guardrails.multilingual` (~68 ms to compile three regex tables at
import, reached through `baselith.core.guardrails.__init__`); making it lazy
while keeping the tables warm at startup needs the guard modules that read them
at import to change with it.

---

## Performance Checklist

Before going to production:

- [ ] LLM Cache enabled for repeated queries
- [ ] Connection pooling configured
- [ ] Lazy loading active for plugins
- [ ] Prometheus metrics configured
- [ ] Grafana Monitoring Dashboard
- [ ] Alert for p95 latency > threshold
- [ ] Load test executed with expected load

---

## Best Practices

!!! tip "Measure First"
    Always use profiling and metrics before optimizing. Don't guess where problems are.

!!! tip "Smart Caching"
    Cache expensive results (LLM, embedding), not everything. Over-caching can cause stale data.

!!! tip "Async Everything"
    All I/O operations must be `async`. A single `time.sleep()` blocks the entire event loop.

!!! warning "Memory Limits"
    Set memory limits for caches and buffers. Without limits, the entire system can crash.

```python
# Example: bound an in-process cache
from baselith.core.cache import TTLCache

# Max 1000 entries (LRU eviction), each expiring after 300 seconds
local_cache: TTLCache[str, object] = TTLCache(maxsize=1000, ttl=300)
```

---

## Agentic runtime: concurrency and per-call overhead

What a tool call, a workflow run and a scan cost on the hot path, and the settings
that move it. Measured on a development laptop (Python 3.12); read the ratios.

| What | Before | After | Where it comes from |
| --- | ---: | ---: | --- |
| Tool gate, read-only tool under an autonomy policy, 8 KB arguments | 2.2 ms | 0.03 ms | The approval preview is built only when a person is asked; the arguments are hashed once per gate ([Orchestration](../core-modules/orchestration.md)) |
| Same, 500-row arguments | 4.2 ms | 0.15 ms | same |
| Durable workflow, 8 branches of 50 ms | 415 ms | 53 ms | `ORCHESTRATOR_DURABLE_PARALLEL=true` ([Workflows](../core-modules/workflows.md#concurrent-durable-fan-out)); the default (off) is unchanged |
| Durable typed-`Agent` run, 3 turns of 4 tool calls of 50 ms (the same without a checkpoint: 170 ms) | 645 ms | 182 ms | same, typed `Agent` and ReAct |
| 8 agents x 8 sync tools of 1 s; an unrelated `to_thread` | waited 3.8 s | no wait | Dedicated tool and sandbox pools, `ORCHESTRATOR_TOOL_THREADS` ([Agent](../core-modules/agent.md#how-a-tool-call-runs)) |
| Indirect-injection scan, cold, 8 KB | 4.4 ms | 1.9 ms | Pattern gates: a pattern runs only if the text holds a literal it needs ([Guardrails](../core-modules/guardrails.md#scan-cost)); verdicts are identical |
| The same text scanned again | 4.4 ms | about 0.05 ms | Verdict cache keyed by digest and policy |
| MCP `structuredContent`, 5,000 rows x 5 fields | 300 ms | 96 ms | Each distinct string scanned once per payload ([MCP](../core-modules/mcp.md)) |
| Tool-argument validation | 446 us | 6.5 us | Validator compiled once per tool ([Reasoning](../core-modules/reasoning.md)) |
| Workflow `TOOL` node, 4 blocking tools of 50 ms | 224 ms event-loop stall | no stall | Run on the tool pool ([Workflows](../core-modules/workflows.md#concurrent-durable-fan-out)) |
| Scheduler pass, 6 due workflows of 50 ms | 306 ms | 51 ms | Due runs start together ([Workflows](../core-modules/workflows.md#scheduled-workflows-workflowscheduler)) |

Two of these are settings and neither is on unless you turn it on:

- **`ORCHESTRATOR_DURABLE_PARALLEL`** (default `false`, the default in 2.0) lets a
  durable run overlap the independent units of its work. Replay is unaffected (steps
  are keyed by content and occurrence), a unit that needs an approval lets the others
  finish their step, a failure cancels the rest. A run recorded under one setting
  resumes under the other.
- **`TASK_QUEUE_MAX_QUEUE_DEPTH`** and **`TASK_QUEUE_MAX_TENANT_INFLIGHT`** (default
  `0`, off) refuse work at the door instead of growing the queue; see
  [Task Queue](../core-modules/task-queue.md#admission-control-task_queue_max_queue_depth-task_queue_max_tenant_inflight).

`ORCHESTRATOR_TOOL_THREADS` sizes each of the two dedicated blocking-work pools
(synchronous tool calls; sandbox container waits). Unset it is what the interpreter's
default executor had (`cpu_count + 4`, at most 32), so throughput is the same and only
the interference with short infrastructure calls goes. Raise it when tools are mostly
waiting on the network and the pool is the limit; leave it when they are CPU-bound.

---

## Microbenchmarks

Throughput of the small, hot, in-process primitives the framework runs on nearly
every request — no network, DB, or LLM calls, so the harness is deterministic and
reproducible:

```bash
python benchmarks/run.py            # human-readable
python benchmarks/run.py --markdown # Markdown (table below)
```

Representative single-machine run (Python 3.12):

| Operation | Throughput (ops/sec) | Latency (µs/op) |
| --------- | -------------------: | --------------: |
| prompt render (`{{var}}`) | 1,085,844 | 0.921 |
| scope match (wildcard) | 5,513,820 | 0.181 |
| webhook HMAC sign | 681,716 | 1.467 |
| cursor paginate (1k seq) | 832,747 | 1.201 |
| per-tenant key derive (HKDF) | 105,422 | 9.486 |
| field encrypt+decrypt (AES-GCM) | 293,325 | 3.409 |
| JSON codec dumps | 395,269 | 2.530 |
| stdlib json.dumps | 410,574 | 2.436 |

Every request-path primitive is **sub-10µs**; most are well under 1µs. The
JSON codec row is the stdlib C encoder behind a thin wrapper (native `datetime`,
`UUID`, `Enum` and dataclass support, `NaN` written as `null`), so it tracks plain
`json.dumps`. A native JSON extension is several times faster, but the one the
framework used had four memory-safety advisories with no fixed release (see the
[upgrade notes](upgrade-notes.md)), and the cost is microseconds on a response
payload. Numbers are **indicative and machine-specific** — run the harness on
your own hardware before quoting; use them for relative comparison and
regression spotting. See `benchmarks/README.md`.

The harness also times the in-memory queues and the workflow executor's per-step
overhead on no-op nodes, with and without a checkpoint write
(`python benchmarks/run.py --only workflow`). The task queue behind
`baselith.core.task_queue` is RQ on Redis and has no in-memory backend, so
"enqueue then dequeue" is measured on the two in-memory queues the core ships
with a pluggable backend. From a separate run on a busy development laptop
(Python 3.12; read the ratios, not the absolute figures):

| Operation | Throughput (ops/sec) | Latency (µs/op) |
| --------- | -------------------: | --------------: |
| event stream append+read+ack (in-memory, 10,000-record log) | 1,133 | 882.450 |
| webhook outbox enqueue+claim+complete (in-memory) | 272,369 | 3.671 |
| workflow step, no-op node (non-durable) | 271,929 | 3.677 |
| workflow step, no-op node (durable: one checkpoint step per node) | 25,947 | 38.541 |

The event stream's read scans the retained log, so its cost grows with the
retention (up to its 10,000-record cap): the harness fills the log first and
measures the steady state of a stream that has been running. A durable workflow
step costs about ten times a plain one; that is the price of replay on resume.
