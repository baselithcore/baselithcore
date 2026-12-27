# Runtime Tuning & Operational Knobs

This page documents the operational environment variables and the
standards-alignment behaviours introduced by the modern best-practices hardening
pass. All knobs are opt-out where a safe default exists.

## Environment variables

| Variable | Default | Applies to | Effect |
|----------|---------|-----------|--------|
| `BASELITH_MIGRATION_LOCK_TIMEOUT` | `5s` | Alembic migrations | Postgres `lock_timeout` for the migration session. Fails a blocked DDL fast instead of piling up application connections during a rolling deploy. Accepts a Postgres interval (`5s`, `250ms`, `5000`). |
| `BASELITH_MIGRATION_STATEMENT_TIMEOUT` | `0` (disabled) | Alembic migrations | Postgres `statement_timeout` for the migration session. Left disabled so long `CREATE INDEX CONCURRENTLY` builds are not aborted; set it to cap slow migrations. |
| `BASELITH_LLM_PROMPT_CACHE` | `true` | Anthropic provider | Marks the system prompt (the stable instructions/tool/RAG/memory prefix) with an ephemeral `cache_control` breakpoint so Anthropic reuses it (~5 min TTL) instead of re-billing it every call. Set to `false` to disable. |
| `BASELITH_TOOL_OUTPUT_MAX_CHARS` | `8000` | Agent loop | Character budget for a single tool result / observation before it is head+tail truncated (see below). `0` disables truncation. |
| `BASELITH_IDEMPOTENCY_ENABLED` | `true` | API | Enable the `Idempotency-Key` replay middleware (see below). |
| `BASELITH_IDEMPOTENCY_TTL_SECONDS` | `86400` | API | Upper bound on how long a captured response is replayable for a given key; bearer-token replays are additionally capped by the token's own `exp` / the access-token lifetime. |
| `BASELITH_IDEMPOTENCY_MAX_BODY_BYTES` | `1048576` | API | Responses larger than this are streamed through and not cached. |
| `BASELITH_IDEMPOTENCY_ALLOW_ANONYMOUS` | `false` | API | Allow replay for callers presenting **no** credential, bucketed per source address. Off by default: such callers would otherwise share one bucket and could replay each other's responses (see below). |
| `UVICORN_KEEP_ALIVE` | `75` | API (all three entry points) | Seconds an idle client connection is kept open. uvicorn's own default is 5s — *shorter* than the upstream idle timeout of nginx, ALB and Envoy (60s), so the proxy reuses sockets the app already closed and surfaces sporadic `502`s. Keep it longer than your proxy's. |
| `GRACEFUL_SHUTDOWN_TIMEOUT` | `30` | API (all three entry points) | Seconds to drain in-flight requests and streams on `SIGTERM` before lifespan teardown. Keep `preStop + this + 40s` (the teardown deadline) within the orchestrator's termination grace — the Helm chart sets 80s for the default 30s; see [Connection-pool drain on shutdown](#connection-pool-drain-on-shutdown). |
| `UVICORN_LIMIT_CONCURRENCY` | unset (no limit) | API (all three entry points) | Load shedding: above this many concurrent connections/tasks uvicorn answers `503` immediately instead of queueing work until the client or the proxy times out — an explicit "over capacity" the proxy and the HPA can act on, where unbounded queueing shows up as latency collapse across every request. Size it from a load test against one replica; leave unset to keep uvicorn's default. |
| `UVICORN_LIMIT_MAX_REQUESTS` | unset (off) | API (image `CMD`, `python backend.py`, `baselith run`) | Recycle a worker after this many requests — the defence against slow memory growth in a long-lived process. **Only honoured with `WEB_CONCURRENCY` > 1**: the multiprocess supervisor restarts the worker that exited, whereas a lone server process has no supervisor, so the same setting would end the process and the container after N requests. With one worker (or `--reload`) it is ignored and a line on stderr/the log says why; a non-integer or `0` is ignored too. Use it with `PROMETHEUS_MULTIPROC_DIR` aggregation: the dead worker's live gauges are reaped when its replacement starts. |
| `UVICORN_LIMIT_MAX_REQUESTS_JITTER` | unset (`0`) | API (same) | Random extra requests (0..N) added to each worker's limit, so workers started together do not all restart together. Ignored without `UVICORN_LIMIT_MAX_REQUESTS`, and — in the Python entry points — dropped with a warning on a uvicorn too old to know `limit_max_requests_jitter` (the image's locked uvicorn knows it). |
| `UVICORN_ACCESS_LOG` | `true` | API (same) | uvicorn's per-request access line. `false`/`0`/`no`/`off` switches it off — for a deployment whose gateway already logs every request, where the line is a duplicate that costs a log write per request. On unless set. |
| `BASELITH_MEMORY_HYBRID_RECALL` | `true` | Memory | Fuse dense (cosine) recall with a BM25 keyword pass via RRF (see below). Set to `false` for the legacy pure-cosine path. |
| `BASELITH_MEMORY_TTL_ENFORCE` | `true` | Memory | Enforce `TierConfig.ttl_seconds`: expired MTM/LTM items are swept during consolidation/compression and via `purge_expired()`. Set to `false` for legacy capacity-only eviction. |
| `BASELITH_REACT_HISTORY_MAX_TOKENS` | `8000` | Agent loop | Token budget for ReAct loop history (`baselith/core/reasoning/history.py`): beyond it, the oldest thoughts/observations are deterministically collapsed to head-excerpts (newest turns stay intact) so long runs have bounded prompt cost and never overflow the context window. `0` disables compaction. With `ORCHESTRATOR_COMPACTION_SUMMARIZE=true` the native loop first condenses older complete turns into one untrusted summary turn (one LLM call, falls back to the deterministic pass on failure). |
| `BASELITH_REACT_HISTORY_LOW_WATER` | `1.0` | Agent loop | Fraction of `BASELITH_REACT_HISTORY_MAX_TOKENS` a compaction pass trims down to. At `1.0` a pass stops at the budget, so once a run's history is full it is trimmed again on every turn and the prompt-cache prefix is rewritten each time. A value below `1.0` (for example `0.6`) trims further in one pass and leaves the prefix unchanged for the turns that follow, at the price of shortening older tool results sooner. Values outside `(0, 1]` read as `1.0`. |
| `BASELITH_SCRATCHPAD_TTL_SECONDS` | `86400` | Memory | Sliding TTL for `RedisScratchpadBackend` threads (refreshed on write). `0` disables expiry. |
| `BASELITH_MEMORY_DECAY_PRUNE` | `false` | Memory | Run relevance-decay pruning (`RelevanceCalculator`: exponential age decay × importance) during maintenance sweeps — items past `max_age_days` or under `pruning_threshold` are evicted from MTM/LTM. `prune_low_relevance()` stays callable directly either way. |
| `BASELITH_MEMORY_RERANK` | `false` | Memory | Cross-encoder re-ordering of recalled top-k (reuses the chat reranker). Off by default: heavy optional dependency + hot-path latency. Fail-open; order-only (never changes which k items return). |
| `BASELITH_CACHE_XFETCH_BETA` | `1.0` (on) | Cache | XFetch probabilistic early refresh on `RedisTTLCache`: as an entry nears expiry, one caller probabilistically recomputes it *before* the TTL lapses while everyone else keeps being served — no synchronized cold key. `1.0` is the canonical setting; higher = earlier refreshes, lower = later; `0` disables. Does not apply to conversation history: that cache is always built with early refresh off, because a turn that reads an early miss has nothing to recompute the history from (see [Chat › Conversation History](../core-modules/chat.md#conversation-history)). |
| `CACHE_CROSS_WORKER_SINGLE_FLIGHT` | `false` | Cache | Opt-in **cross-worker** coalescing of cache-miss fills: one worker per key computes via a Redis `SET NX EX` lock; the others read the winner's value back out of the shared cache. Only takes effect where the backing cache is genuinely shared (Redis); fail-open to in-process coalescing when Redis is unreachable (see below). |
| `BASELITH_SWARM_MAX_SUBTASKS` | `4` | Swarm | Hard cap on model-emitted sub-tasks per decomposition — bounds the dynamic agents and parallel executions a single LLM completion can spawn (the "2-4" in the prompt is advisory only). Min 1. |
| `INDEX_BATCH_SIZE` | `32` | Indexing | Documents accumulated before a single `vectorstore.index()` call during bulk ingestion — one embedding pass + one bulk upsert per batch instead of a round-trip per document. Min 1. |
| `INDEX_MAX_CONCURRENCY` | `8` | Indexing | Max concurrent vector-store round-trips when deleting stale documents (`bounded_gather`) — bounds fan-out when a source is emptied of thousands of docs. Min 1. |
| `MINERU_MAX_BYTES` | `52428800` | OCR | Reject a document larger than this before the MinerU pipeline runs (untrusted-input guard; documents may arrive from the web crawler). `0` disables the cap. |
| `MINERU_MAX_PAGES` | `500` | OCR | Reject a PDF with more pages than this before parsing. `0` disables the cap. |
| `MINERU_TIMEOUT_SECONDS` | `300` | OCR | Wall-clock timeout for a single MinerU parse (runs on a dedicated bounded pool, off the shared executor). `0` disables the timeout. |
| `MINERU_MAX_CONCURRENCY` | `2` | OCR | Max concurrent MinerU parses (dedicated thread pool). Bounds memory/VRAM. Min 1. |
| `MCP_HTTP_MAX_SESSIONS_PER_CLIENT` | `64` | MCP HTTP | Cap on live Streamable-HTTP sessions a single authenticated identity may hold at once — a client cannot mint sessions unbounded and pin memory for the whole TTL. `0` disables the cap. With `MCP_HTTP_REQUIRE_AUTH=false` the owner is the peer address, so one unauthenticated client no longer exhausts the cap for everyone. |
| `MCP_HTTP_RATE_LIMIT_PER_MINUTE` | `120` | MCP HTTP | Per-identity request budget for the MCP endpoint, metered on `mcp:<tenant>:<user_id>` (or `mcp:<peer address>` when auth is disabled) through the shared `RateLimiter`. Over budget → `429` + JSON-RPC `-32003`; `503` + `-32003` when the limiter backend is down under `RATE_LIMIT_FAIL_MODE=closed`. `0` disables the limit. |
| `MCP_HTTP_REQUIRED_SCOPE` | `mcp:invoke` | MCP HTTP | Capability the authenticated caller must hold to reach the MCP surface; `403` + JSON-RPC `-32002` without it. Empty string disables the check. See [MCP › Capability gate](../core-modules/mcp.md#capability-gate). |

## Bulk-ingestion batching

`IndexingService._process_source` accumulates parsed documents and flushes them
in batches of `INDEX_BATCH_SIZE` through a single `vectorstore.index(documents=…)`
call (one embedding forward pass + one bulk upsert per batch) rather than one
round-trip per document. A batch that fails is retried document-by-document so a
single poison document cannot drop the whole batch. Stale-document deletion fans
out through `baselith.core.utils.concurrency.bounded_gather` with an `INDEX_MAX_CONCURRENCY`
ceiling. The spaCy metadata pass in the filesystem source now runs in the
executor (off the event loop) with the lemmatizer/attribute-ruler pipes disabled.

## MinerU untrusted-document hardening

Documents can reach the OCR path from the web crawler, so MinerU parsing is
bounded: a byte cap (`MINERU_MAX_BYTES`) and page cap (`MINERU_MAX_PAGES`) reject
oversized input before the ML pipeline runs, `do_parse` executes on a dedicated
bounded thread pool (`MINERU_MAX_CONCURRENCY`, never the shared default executor
that request handling uses) under a wall-clock `MINERU_TIMEOUT_SECONDS`, and an
`*-http-client` backend's `server_url` is scheme/host-validated (https anywhere,
plaintext http only to an internal/loopback host) so document bytes are not
shipped to an arbitrary remote endpoint.

## Prompt caching (Anthropic)

The system prompt is the stable prefix re-sent on every call. When it exceeds
the model's cache minimum (~1024 tokens Sonnet / 2048 Haiku), it is sent as a
`cache_control: ephemeral` content block. On a cache hit, Anthropic returns the
reused input under `cache_read_input_tokens`; the provider now sums
`input + output + cache_read + cache_creation` so usage accounting is not
under-counted. Typically a large input-cost and latency win on long prefixes.

The plain-text paths (`generate` and the text stream) mark more than the system
prompt: a prompt that says where its stable prefix ends (a `SegmentedPrompt`,
which the RAG handlers build) is split at those points, and each prefix that
reaches the minimum gets its own breakpoint. A breakpoint costs a cache write
(1.25x) the first time and only pays back when a later request reads it, so on a
conversation that has filled its history window set `CHAT_HISTORY_TRIM_STEP` (see
[Chat › Conversation history and the prompt cache](../core-modules/chat.md#conversation-history-and-the-prompt-cache)).
`BASELITH_LLM_PROMPT_CACHE=false` disables all of it. See
[LLM Service › Prompt-cache breakpoints](../core-modules/services.md#prompt-cache-breakpoints-on-the-text-path).

## Tool-output truncation

`baselith.core.orchestration.truncate_tool_output` caps a tool result before it re-enters
the context window, keeping a **head and a tail** (the payload framing and the
trailing status/error) and replacing the middle with a `… [truncated N chars] …`
marker. The cut is deterministic so replayed trajectories stay stable. Wired into
the ReAct observation path; reusable for any handler that renders tool output. An
agent that needs the middle back can be given `tool_output_reader()`
([Agent › Reading the part of an output that was cut](../core-modules/agent.md#reading-the-part-of-an-output-that-was-cut)).

## Hybrid memory recall

`HierarchicalMemory.recall()` now fuses two signals instead of dense-only
cosine: the existing per-tier cosine ranking **and** a BM25 keyword pass over the
in-memory corpus, merged with Reciprocal Rank Fusion. BM25 rescues exact-token
hits (error codes, identifiers, rare terms) that fall below the cosine
threshold, while RRF makes the merge scale-free so STM/MTM/LTM scores no longer
have to share a scale. Near-duplicate contents across tiers are collapsed. The
query is still embedded exactly once (BM25 needs no embeddings). Set
`BASELITH_MEMORY_HYBRID_RECALL=false` to restore the pure-cosine path.

## RFC 9457 error responses

Every API error is now emitted as
[RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) `application/problem+json`,
including `HTTPException` and request-validation failures (previously the API
served two shapes). The document carries `type` (a stable `urn:baselith:error:*`
classifier), `title`, `status`, `detail`, `instance`, plus the `code` and
`request_id` extension members, plus `trace_id` when the request was traced;
validation errors add an `errors` array.

**Back-compat:** `detail` is a first-class RFC 9457 field, so consumers reading
`response["detail"]` keep working. `HTTPException` response headers (e.g.
`WWW-Authenticate`, `Retry-After`) are preserved.

## Rate-limit response headers

A `429 Too Many Requests` carries `RateLimit-Limit`, `RateLimit-Remaining`,
`RateLimit-Reset` and the standard `Retry-After` header (the reset seconds come
from the same atomic Redis round trip). `Retry-After` is the authoritative
signal; the three `RateLimit-*` names are those of the early revisions of the
IETF rate-limit header draft (not its current structured fields) and are sent
on `429` only, never on a successful response. All four are CORS-exposed to
browser clients. Rate-limit keys
are **tenant-scoped** (`{tenant}:{role}:…`) so buckets never collide across
tenants and per-tenant policies can be layered on later.

## Idempotency-Key replay

Mutating requests (`POST`/`PUT`/`PATCH`/`DELETE`) that carry an
`Idempotency-Key` header have their response captured and stored in Redis; a
later request with the same key **replays** the stored response (with an
`Idempotency-Replayed: true` header) instead of re-executing the side effect —
so a client or proxy retry never double-charges, double-writes, or double-sends.

The middleware is **pure ASGI** and streaming-safe: a `text/event-stream`
response (or one larger than `BASELITH_IDEMPOTENCY_MAX_BODY_BYTES`) is forwarded
chunk by chunk and never cached. A concurrent duplicate still in flight gets
`409 Conflict`; `5xx` responses are never cached (a retry gets a fresh attempt).
It is **fail-open** — if Redis is unavailable the request proceeds normally.

The check that runs before every keyed request — replay a stored response, or
claim the in-flight lock — is **one atomic Redis round trip** (a Lua script,
registered once per process, in `baselith/core/middleware/_idempotency_store.py`). It
used to be a `GET` followed by a `SET NX`, plus a third `GET` when the lock was
held to cover the gap between the two; inside one script there is no gap, so
the hot path costs a single Redis latency and the `409` needs no re-check.

Replay is **credential-scoped**: the storage key includes a hash of the
`Authorization`/`X-API-Key` header, because the middleware replays *before*
route authentication runs — without this, a caller reusing another client's
`Idempotency-Key` on the same path would be served that client's cached
response. A rotated token simply misses the cache and executes fresh, which is
safe. Only a credential that **verifies** gets a bucket (the check reuses the
auth memo the tenant layer already filled, so it costs nothing extra): an
invalid key or a Basic header is treated like no credential. The request path
is hashed into the key rather than embedded, and nothing is stored unless a
route matched — `404` and `405` are never cached — so an unauthenticated caller
cannot fill Redis with 24-hour entries by spraying random paths.

The request **body and query string are bound to the key**: the body's SHA-256,
computed as the handler reads it, and a SHA-256 of path + query string are
stored with the response, and a retry with the same key but a different body or
a different query (`?amount=10` vs `?amount=99`) gets **`422`** (per the IETF
`Idempotency-Key` draft) instead of the stale response. The in-flight lock is re-armed every third of its TTL
while the handler runs, so a long agent loop cannot lose it and let a retry
execute the side effect twice. A stored gzip body is decompressed for a retry
whose `Accept-Encoding` does not include gzip.

A stored response also never **outlives the credential that earned it**. The
configured TTL is an upper bound; for a bearer token the entry expires with the
token — its `exp` claim when it is a readable JWT (read without verification,
which can only *shorten* the window: the route already verified it when the
response was stored), else the configured access-token lifetime. Otherwise a
token revoked or expired mid-day would keep replaying cached `2xx` responses
for the full 24h, since replay is served before route auth runs. API keys do
not expire (revocation is a denylist the route enforces) and keep the full TTL.

A caller presenting **no credential** gets **no idempotency at all**: the
request executes normally, nothing is stored, nothing is replayed. Anonymous
callers used to share a single `anon` bucket, which left the `Idempotency-Key`
as the only thing separating them — and a key is not a secret (clients log it,
put it in retry metadata, derive it from request content), so guessing or
observing one was enough to be served someone else's response. Idempotency
exists for the client retrying *its own* request, and such a client can always
present the same credential, so nothing real is lost.

Deployments that intentionally run unauthenticated (`AUTH_REQUIRED=false` on a
trusted network) can set `BASELITH_IDEMPOTENCY_ALLOW_ANONYMOUS=true` to restore
replay for anonymous callers, bucketed by the **transport peer address**
(the ASGI `client` address, never `X-Forwarded-For`, which the caller
controls). This is a weak discriminator — callers behind the same NAT or
reverse proxy share one bucket and therefore each other's replays — which is
exactly why it is opt-in.

## Cache TTL jitter & embedding single-flight

Two stampede protections on the Redis-backed caches (2026-07 performance pass):

- **TTL jitter** — every `RedisTTLCache` write (`set`/`set_many`) spreads its
  TTL by up to **+10%** so entries written in the same burst don't all expire
  at once (synchronized mass-miss against the embedder or LLM on window
  rollover). No knob: the jitter is always on and only ever *extends* the TTL.
- **Embedding single-flight** — concurrent misses for the *same single text*
  (the stampede-prone shape: many requests embedding the same query) are
  coalesced in `CachedEmbedder.encode`: only the first caller runs the model;
  the others await the same in-flight result. Batch encodes are untouched to
  preserve model-level batching.

  By default coalescing is per event loop only — with `WEB_CONCURRENCY>1` or
  several pods, W workers still encode the same text W times. Setting
  `CACHE_CROSS_WORKER_SINGLE_FLIGHT=true` adds a cross-worker layer
  (`LayeredSingleFlight`): one worker per key wins a Redis `SET NX EX` lock,
  computes and publishes to the shared cache; the losers poll the cache and
  return the winner's value. `CachedEmbedder` enables this layer only when its
  *resolved* cache is a `RedisTTLCache` — over a process-local fallback the
  loser has nothing to re-read, so the distributed lock would only add latency.
  Fail-open: if Redis is unreachable, behaviour degrades to plain in-process
  coalescing, never to an error. Full design in
  [Cache — single-flight](../core-modules/cache.md#single-flight-stampede-protection).

## LLM call deadline propagation

`LoopLimits.max_seconds` gives an orchestrated request a wall-clock deadline;
since the 2026-07 pass it is enforced **per provider call**, not just between
loop ticks: every non-streaming `LLMService` generation (plain and structured)
is awaited through the ambient `LoopBudget`'s `remaining_seconds()`, so the
per-call timeout shrinks as the request ages and a single slow provider call
can no longer outlive the request deadline. An overrun cancels the underlying
call and raises `BudgetExceededError("max_seconds")` — the same signal the
loop's `tick()` raises. Outside an orchestrated request (no ambient budget or
no `max_seconds`) nothing changes. The static SDK timeout
(`LLM_REQUEST_TIMEOUT`, default 120 s) still applies as the outer bound (for
Anthropic, whose replies are read as a stream, it bounds each silence), and
now covers **all** providers: Ollama and HuggingFace clients previously had no
deadline and could pin a worker on a hung local server.

## Semantic-cache & recall memoization

Three allocation/CPU hot spots removed in the 2026-07 pass, all
behavior-preserving:

- **Semantic LLM cache** — the per-tenant stacked embedding matrix is now
  cached and reused across similarity lookups; any write/eviction/expiry
  invalidates it under the same lock. Previously every lookup re-allocated an
  `(entries × dim)` matrix. Expiry sweeps are additionally **interval-gated**
  (at most one full scan per tenant per 60 s, matching `TTLCache`); reads stay
  exact via a per-entry timestamp check, so an expired entry is never served
  between sweeps.
- **Hierarchical memory BM25** — the keyword pass of hybrid recall memoizes
  per-document token statistics (content-keyed) and reuses the whole index
  when the corpus is unchanged between recalls. Scoring is bit-identical to a
  fresh build (`BM25Index.index_tokenized`).
- **Consolidation embeddings** — memory clustering now issues one batched
  `encode()` over all items instead of N per-item model calls.

## Checkpoint serialization

`PostgresCheckpointStore.save` serializes with the JSON codec and, once the
payload exceeds **256 KB**, pushes the dump off the event loop with
`asyncio.to_thread`. Serialization stays strict (no `default=` fallback): a
non-JSON-serializable step result fails loudly, exactly as before.

On top of that, per-tool-step persistence is now **incremental**:
`CheckpointManager.run_step` calls the store's optional `save_step()`
fast-path, which appends only the new step entry and its trajectory element
(`jsonb_set`) and merges the run's other top-level fields — budget,
`plugin_data`, inputs, status, lease — with `||`, instead of re-serializing the
whole accumulated state. Cumulative bytes written over an
n-step run drop from O(n²) to O(n); a `load()` after incremental writes is
byte-identical to one after full saves. Stores implementing only the
`CheckpointStore` protocol (no `save_step`) keep working through the full
`save()` path; the first write of a fresh run also falls back to the full
upsert.

## Connection-pool drain on shutdown

The teardown is an ordered list of named steps (`baselith.core.api._shutdown`):
runtime services, orchestrator drain, background tasks, retention and
regulatory subsystems, plugins, lazy registry, shared clients, usage sinks,
pending audit events, sync inference, rate limiter, OpenTelemetry flush,
bootstrapper, then the Postgres and Redis pools. `run_shutdown_steps()` bounds
each awaitable step (15 s by default; 30 s for the orchestrator drain and
plugin shutdown), logs a failure as `shutdown_step_failed step=<name>` with
the traceback, and always moves on — one failing step used to skip every step
after it, leaving pools undrained and telemetry unflushed. The shutdown log
line names any failed steps.

**One deadline for the whole teardown.** Per-step timeouts alone added up to
minutes, far past the pod's grace, so a slow drain or plugin shutdown used the
time and SIGKILL landed before the flushes. The lifespan now runs the steps
under `TEARDOWN_BUDGET_S` (40 s). The flushes that lose data when skipped —
`usage_sinks` (6 s), `audit_events` (4 s), `telemetry` (5 s), `db_pool` (3 s)
and `redis_pools` (2 s) — are **critical** and declare a reserve; every step
before them is clipped so those 20 s stay available, and a non-critical step
reached with no budget left is skipped and logged as
`shutdown_step_skipped step=<name> reason=budget`. A critical step always gets
at least its reserve, even after a synchronous step overran. The OpenTelemetry
flush runs off-loop (`asyncio.to_thread`), so a collector that stopped
answering is bounded like every other step. `audit_events` awaits the
fire-and-forget `audit_emit()` writes still in flight
(`flush_pending_audit_events`) before the pools close; what is still pending
after its timeout is cancelled and counted in `audit_flush_incomplete`.

The budget the deployment has to grant, in order:

| Phase | Default | Where |
|---|---|---|
| `preStop` sleep (endpoint removal reaches the proxies) | 5 s | Helm `deployment.yaml` |
| HTTP drain, then readiness already 503 | 30 s | `GRACEFUL_SHUTDOWN_TIMEOUT` (`backend.py`, the image `CMD`, `core-entrypoint.sh`) |
| Lifespan teardown | 40 s | `baselith.core.api._shutdown.TEARDOWN_BUDGET_S` |
| **`terminationGracePeriodSeconds`** | **80 s** | Helm `values.yaml` (5 + 30 + 40, plus 5 s to exit) |

A unit test (`tests/unit/helm/test_helm_chart_shutdown_budget.py`) reads all
four from their sources and fails when the grace stops covering the sum, or
when the three entry points disagree on the drain default. Raise
`terminationGracePeriodSeconds` whenever you raise `GRACEFUL_SHUTDOWN_TIMEOUT`.

The FastAPI lifespan shutdown explicitly closes the shared Postgres
connection pools (`baselith.core.db.connection.close_async_pool`) and the shared Redis
pools (`baselith.core.cache.redis_cache.close_redis_pools`) instead of relying on
garbage collection. uvicorn drains in-flight requests before running lifespan
shutdown, so the close is safe and rolling deploys release server-side
DB/Redis resources promptly. `baselith/core/resilience/shutdown.py` (`GracefulShutdown`)
is deliberately **not** installed inside the FastAPI app: it would replace
uvicorn's own SIGTERM/SIGINT handlers; it remains available for standalone
(non-uvicorn) embeddings of the runtime.

## Startup heap freeze

The last thing the lifespan does before it yields is `gc.collect()` followed
by `gc.freeze()`. Everything startup built — the app and its routers, the
plugin registries, the config singletons, the pools — lives until shutdown,
yet every full collection re-walked it: on the built app that is about 140k
tracked objects, and a gen-2 pass measured 16ms before the call and 0ms
after. Request-time garbage is collected exactly as before; what the pass no
longer traverses is the part that was never garbage. The collect first drops
the garbage startup itself left behind, so the permanent generation holds
only what lives. The lifespan shutdown calls `gc.unfreeze()`, so a process
that runs several lifespans — the test suite — is not left with a permanent
generation it never asked for. Each uvicorn worker runs its own lifespan and
freezes its own heap.

## Per-request auth memo (quota + route auth)

When quotas are enabled, `QuotaMiddleware` authenticates the request before the
route's own auth dependency runs. The middleware now memoizes the verified
principal in the request scope; `SecurityManager.enforce_auth` reuses it only
when **both** the raw `Authorization` header and the `AuthManager` instance
match, otherwise it re-authenticates from scratch. Net effect: one token
verification per request instead of two, with no trust widening.

## Container build reproducibility

There is one `Dockerfile`, multi-stage, and local, dev and production all
build it. It pins PyTorch (`torch==2.13.0`, CPU wheels, in step with
`uv.lock`) so the largest dependency no longer floats between builds.
`torchvision` comes from the same CPU index, pinned to the paired release
(`0.28.0`), because `docling` in the `documents` extra depends on it and the
PyPI wheel is built against the CUDA torch; `torchaudio` is not installed,
because nothing imports it. Every install targets the `/install` prefix the
runtime stage copies, with that tree on `PYTHONPATH` for the later installs —
otherwise pip would consider a torch living in the build stage's own
site-packages "already installed" and resolve nothing into the runtime, or
fetch the CUDA build from PyPI. The build stage is not pinned to
`$BUILDPLATFORM`: it produces native wheels that are copied verbatim, so it
must run on the target architecture or the arm64 image of a multi-arch push
would carry amd64 `.so` files — which is why the release workflow builds each
platform on a runner of that architecture.

The image precompiles the application tree (`python -m compileall
--invalidation-mode checked-hash`) — pip already ships bytecode for
site-packages, but the application itself (`backend.py` and the whole `baselith`
package, its facade included) is copied as source and every worker recompiled it
on boot. Hash-checked `.pyc` files stay valid
regardless of mtimes and are re-validated against the source, so a bind-mounted
edit in development is never served from a stale cache.

The second half of that follow-up is closed by the consolidation: there is no
longer a single-stage image whose runtime layer carries the compiler
toolchain, because there is no longer a second image. What remains is pinning
the rest of `requirements.txt` from `uv.lock` via `uv export --frozen`, which
needs the intended optional-extra set decided first.

The runtime also caps the numerical thread pools (`OMP_NUM_THREADS=1`,
`OPENBLAS_NUM_THREADS=1`, `TOKENIZERS_PARALLELISM=false`). torch and OpenBLAS
otherwise size their pools from the number of CPUs they can see, which is the
**host's** count and not the container's CPU limit, so every uvicorn worker
started a pool per host core and they contended for a fraction of a core. The
released image was missing these — only the local/dev one had them — which is
the kind of divergence that disappears when there is one file. Raise them
deliberately, together with the pod's CPU request, if you profile a CPU-bound
embedding path.

Outside the image — a VM or bare-metal host started with
`baselith run --workers N`, or `uvicorn backend:app` with `WEB_CONCURRENCY=N` —
nothing sets those variables, and each worker sized its pool to every core:
four workers loading an embedding model at once ran 32 threads on 8 cores.
`baselith.core.config.concurrency.share_cpu_threads()` now gives each worker
`cpus // N` threads (at least one) through `OMP_NUM_THREADS`,
`MKL_NUM_THREADS` and `OPENBLAS_NUM_THREADS`. `backend.py` calls it before
anything imports torch or numpy, and `baselith run` before it spawns the
workers. A value you set yourself always wins, and a single-process run is left
alone.

## OpenTelemetry GenAI semantic conventions

LLM spans now use the OTel
[GenAI semantic conventions](https://github.com/open-telemetry/semantic-conventions-genai):
`gen_ai.operation.name`, `gen_ai.provider.name` (plus the deprecated
`gen_ai.system` for one window), `gen_ai.request.model`,
`gen_ai.request.temperature`/`max_tokens`,
`gen_ai.usage.input_tokens` (cached tokens included)/`output_tokens`,
`gen_ai.usage.cache_read.input_tokens`/`cache_write.input_tokens` and
`gen_ai.response.finish_reasons`. App-specific fields (cache hits,
prompt length) live under the `gen_ai.baselith.*` extension namespace. Standard
GenAI observability dashboards light up without custom mapping. The full
attribute table and the deprecation notes are in
[Observability › GenAI semantic conventions](../core-modules/observability-module.md#genai-semantic-conventions-genai_semconvpy).

## 2026-07-10 performance additions

- **Retrieval fallbacks are single grouped queries.** Both retrieval fallbacks
  (initial recall *and* the rerank fill) now issue ONE Qdrant
  `query_points_groups` call (`group_by=document_id`, `group_size=1`,
  `must_not` on already-seen ids) instead of one `query_points` per unseen
  indexed document — the fan-out scaled O(corpus size) per chat request.
- **Explicit-doc-match memoization.** The per-request scan that matches query
  text against indexed titles/filenames memoizes each document's lowered
  title/filename/path and stems, keyed by document id and validated against
  the raw metadata triple (an in-place metadata update invalidates only its
  own entry). Previously every chat request paid three `str.lower()` calls
  and up to three `Path()` allocations per indexed document.
- **hiredis parser.** The `redis` dependency now installs the `hiredis` extra;
  redis-py auto-detects it and switches to the C reply parser (largest gains
  on bulk replies such as `mget` of cached LLM payloads). RESP3 (`protocol=3`)
  is deliberately NOT enabled — it changes some reply shapes and buys nothing
  without client-side caching.
- **Idempotency replay.** The `Idempotency-Key` middleware serializes/parses
  stored responses with the JSON codec; entries written by an earlier encoder
  still parse.
- **Token estimation off-loop.** `estimate_tokens_async` mirrors
  `estimate_tokens` but runs the exact tiktoken encode in a worker thread for
  texts over 64 KiB (the LLM service uses it on all request paths); small
  prompts stay inline where a thread hop would cost more than it saves.
- **Lazy SQL-text stringification.** The cost-control DB tracking passes the
  raw psycopg query object through and stringifies only when a positive
  `SQL_QUERY_LIMIT` actually consumes the text.
