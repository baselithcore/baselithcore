# Caching System

The `baselith/core/cache/` module provides a **pluggable caching system** with three implementations behind one protocol: an in-memory TTL + LRU cache (`local_cache.py`), a Redis-backed cache, and a semantic (vector-similarity) LLM response cache. There is no on-disk file cache.

## Module Structure

```txt
baselith/core/cache/
├── protocols.py       # CacheProtocol family — typed Protocol interfaces
├── local_cache.py     # TTLCache — in-memory async TTL + LRU cache
├── ttl_cache.py       # Backward-compat re-export of TTLCache
├── redis_cache.py     # RedisTTLCache — Redis-backed async cache + async pools
├── redis_vector.py    # RedisVectorCache — embedding vectors as raw float32 bytes
├── redis_sync.py      # Shared bounded pools for the *synchronous* client
├── semantic_cache.py  # SemanticLLMCache — exact → fingerprint → embedding LLM cache
├── semantic_embedding.py   # PromptEmbeddingMixin — lazy embedder + embedding memo
├── semantic_maintenance.py # EntryMaintenanceMixin — TTL purge + LRU eviction
├── fingerprint.py     # Word n-gram fingerprints + Jaccard (static-lookup tier)
├── single_flight.py   # SingleFlight / RedisSingleFlight — miss coalescing
└── metrics.py         # CacheMetricsCollector — hit/miss/eviction analytics
```

---

## TTL Cache (In-Memory)

Best for: single-process deployments, ephemeral data, rate limiting.

```python
from baselith.core.cache import TTLCache  # defined in baselith.core.cache.local_cache

cache = TTLCache(maxsize=1000, ttl=300)  # 5-minute TTL, LRU eviction

await cache.set("key", {"data": "value"})
value = await cache.get("key")   # None if expired
await cache.delete("key")
await cache.clear()

# Batch operations
await cache.set_many([("a", 1), ("b", 2)])
values = await cache.get_many(["a", "b"])
```

`maxsize` and `ttl` both default to values from the cache config when
omitted; both must be positive. The TTL is fixed at construction —
`set()` takes only `(key, value)`. The interface is fully async.

Inserting into a full cache evicts the least recently used entry in O(1);
expired entries are swept on a 60-second interval (and dropped on read), not
by a full-store scan on every insert.

---

## Redis Cache (FalkorDB Compatible)

Best for: multi-process deployments, session data, shared state. BaselithCore uses the same FalkorDB instance for caching.

`RedisTTLCache` wraps an existing async `Redis` client — it does not take a
URL. Build the client with `create_redis_client()` (or your own), then pass
it in:

```python
from baselith.core.cache import RedisTTLCache
from baselith.core.cache.redis_cache import create_redis_client
from baselith.core.config.cache import get_redis_cache_config

# url is required (keyword-only decode_responses=False); clients share one
# bounded pool per (url, decode_responses)
client = create_redis_client(get_redis_cache_config().url)
cache: RedisTTLCache = RedisTTLCache(
    client,
    prefix="baselith",       # keyword-only; defaults to the configured cache_prefix
    default_ttl=300,         # keyword-only; seconds
)

await cache.set("key", {"data": "value"})
value = await cache.get("key")
```

Configure via `.env`:

```bash
CACHE_REDIS_URL=redis://localhost:6379/1
```

`RedisTTLCache`, `create_redis_client` and the shared pools read
`RedisCacheConfig` (`baselith/core/config/cache.py`, `get_redis_cache_config()`):
`url` ← `CACHE_REDIS_URL` (default `redis://localhost:6379/1`, shared with `StorageConfig`), `cache_prefix`
(default `baselithcore:cache`), `cache_ttl` (default `3600.0` s) and the pool
bounds (`max_connections` default `50`). The async and sync shared pools are
`BlockingConnectionPool`s: at `max_connections` a caller waits up to
`socket_connect_timeout` (default `2.0` s) for a released connection rather
than failing at once with "Too many connections". `StorageConfig.cache_redis_url`
(`baselith/core/config/storage.py`) reads the **same** `CACHE_REDIS_URL` variable with the
same default and is what
`baselith/core/bootstrap/lazy_init.py` and `baselith/core/chat/dependencies.py` use for the
bootstrap client — set the variable and both agree.

### Embedding vectors: `RedisVectorCache`

`RedisTTLCache` stores JSON, the right shape for the chat and rerank caches and the
wrong one for a vector: a 1,024-dimension embedding was `tolist()`-ed into 1,024
`float64` and written as ~20 kB of decimal text (21,707 bytes for a normalized
`float32` vector, measured), then parsed back on every hit. `RedisVectorCache`
(`baselith/core/cache/redis_vector.py`, used by the embedder's cache) stores it as
**one marker byte `0x00` plus little-endian `float32`: 4,097 bytes** (5.3 times
smaller, so a quarter of the Redis memory and network), with no precision lost (the
model produced `float32`); serializing a vector went from 21 µs to 0.2 µs and
parsing it from 14 µs to 0.4 µs. A hit is a writable `float32` `numpy` array
(`numpy` is imported on first use).

The codec is also available as two functions, `encode_vector` and
`decode_vector`, for a cache that keeps its own key scheme: the vector store's
index-time embedding cache uses them (see
[Services](services.md#vectorstore-structure), *Embedding Cache*).

A JSON document never starts with `0x00`, so the format is self-describing, and the
reader still accepts a JSON entry. The embedder writes under a **versioned key
prefix** (`<CACHE_REDIS_PREFIX>:embed:v2:<dim>`), so entries an earlier release wrote
as JSON (`...:embed:<dim>`) are simply never read: the embedding cache starts cold
once, TTL-bounded. In a rolling deploy a replica still on the JSON-only cache that
reads a binary entry treats it as a corrupt entry (it logs, deletes it and
recomputes), never as a wrong answer. A value that is not a one-dimensional
numeric vector keeps the generic JSON form.

### XFetch probabilistic early refresh

`RedisTTLCache` ships with **XFetch** stampede protection (Vattani et al.,
"Optimal Probabilistic Cache Stampede Prevention") enabled by default. As an
entry nears expiry, one caller probabilistically treats a live hit as a miss and
recomputes **before** the TTL lapses, so the herd never hits a synchronized cold
key on rollover (which would otherwise hammer the embedder or LLM).

The behaviour is tuned by `early_refresh_beta` — the constructor kwarg, or the
`BASELITH_CACHE_XFETCH_BETA` env var when the kwarg is unset:

| Value | Effect |
| ----- | ------ |
| `1.0` | Canonical setting and the **default** — the protection is on |
| `0` | Disables early refresh entirely |
| `>1.0` | Recompute earlier (more aggressive) |
| `<1.0` | Recompute later (closer to expiry) |

```bash
# Turn XFetch off (default is 1.0)
BASELITH_CACHE_XFETCH_BETA=0
```

Early refresh is only safe for a value the caller can recompute. The chat
pipeline's conversation-history cache cannot be, so it is built with
`early_refresh_beta=0.0` and the env var does not apply to it — see
[Chat › Conversation History](chat.md#conversation-history).

Independently, each written entry's TTL is jittered by up to +10% so entries
created in the same burst do not all lapse at once.

---

## Semantic Cache

Best for: LLM response caching — avoids redundant inference for semantically identical queries.

```python
from baselith.core.cache import SemanticLLMCache

cache = SemanticLLMCache(
    maxsize=1000,
    ttl=3600,
    threshold=0.92,   # cosine similarity threshold
)

# Store a prompt/response pair
await cache.set(prompt="What is RAG?", response="RAG stands for...")

# Retrieve if a semantically similar prompt exists (returns the response str or None)
hit = await cache.get_similar("Explain RAG to me")
if hit:
    print(hit)        # Cached response string

# Or get the response together with the similarity score
response, score = await cache.get_similar_with_score("Explain RAG to me")
print(response, score)  # ("RAG stands for...", 0.96)
```

The semantic cache uses the same embedding model as the VectorStore, ensuring consistency. It features **asynchronous embedding generation** to prevent blocking the event loop and implements a **multi-tenant LRU (Least Recently Used) eviction policy** based on both access time and frequency (hits).

### Lookup tiers

Every read (`get_similar`, `get_similar_with_score`, `get_or_compute`) walks
three tiers, cheapest first, and stops at the first hit:

| Tier | Key | Cost | Catches |
| ---- | --- | ---- | ------- |
| **Exact** | SHA-256 of the *canonicalized* prompt (`baselith.core.utils.text_canon.canonicalize`: NFKC, accents stripped, casefolded, whitespace collapsed) plus kwargs | hash lookup | `"Perché Python?"` vs `"perche   python?"` |
| **Fingerprint** | Set of canonical word unigrams + bigrams (`baselith/core/cache/fingerprint.py`), Jaccard ≥ `fingerprint_threshold` | set algebra over the tenant's entries, **no embedder call** | punctuation / filler / accent variants: `"What is Python?"` vs `"What is Python"` |
| **Embedding** | L2-normalized prompt embedding, cosine ≥ `threshold` | one encode (tens of ms) + one matrix-vector product | paraphrases: `"Explain RAG to me"` vs `"What is RAG?"` |

The fingerprint tier is the cache's *static lookup*: a deterministic address
computed from the text alone, checked before any model runs — the same
"cheap lookup before expensive computation" split that lookup-based
conditional memory applies inside a model. Bigrams keep word order in play,
so `"translate English to Italian"` and `"translate Italian to English"`
share every unigram but no bigram and fall through to the embedding tier
instead of colliding. A fingerprint hit returns its Jaccard score in the
`(response, score)` tuple; an exact hit returns `1.0`.

```python
cache = SemanticLLMCache(
    threshold=0.85,             # embedding tier (cosine)
    fingerprint_threshold=0.8,  # fingerprint tier (Jaccard)
    fingerprint_enabled=True,   # set False to skip straight to the embedding scan
)
```

Config defaults come from `SemanticCacheConfig`
(`SEMANTIC_CACHE_MAXSIZE=1000`, `SEMANTIC_CACHE_TTL=3600`,
`SEMANTIC_CACHE_THRESHOLD=0.85`, `SEMANTIC_CACHE_FINGERPRINT_ENABLED=true`,
`SEMANTIC_CACHE_FINGERPRINT_THRESHOLD=0.8`); constructor arguments override
them per instance.

### Enabling it in `LLMService`

`LLMService` builds a `SemanticLLMCache` when `SEMANTIC_CACHE_ENABLED=true`
(default `false`) or when constructed with `enable_semantic_cache=True`; an
explicit `enable_semantic_cache=False` opts a service out. Size, TTL and
threshold come from the `SEMANTIC_CACHE_*` settings above (the
`semantic_threshold=` argument overrides the threshold only). It needs the
`[rag]` extra for the embedder, which is loaded off the event loop on the first
lookup. The cache is in-process: each worker holds its own entries.

The similarity tiers match on the prompt alone, so `LLMService` passes a
`namespace=` kwarg: a hash of the model, system prompt, JSON mode,
temperature, `max_tokens` and effort — the same inputs as the exact-cache key,
minus the prompt. Entries are bucketed per tenant *and* namespace, so the same
prompt under a different system prompt or model never hits another
configuration's answer. Direct callers can pass their own `namespace=` to
`set` / `get_similar` / `get_similar_with_score` the same way.

`LLMService` skips the semantic cache entirely, for both lookup and store,
when the prompt embeds retrieved or external content. It detects this by the
untrusted-content envelope (`<untrusted_tool_output …>`), which the RAG
handler, the chat prompt builder and the history renderer put around retrieved
chunks, earlier turns and tool output. Such a prompt is mostly shared context
and only a little question. Two different questions over the same chunks
therefore match each other on the fingerprint tier (Jaccard above 0.8) and on
the embedding tier (an audit measured a cosine of 0.97), and the second
question would be served the first one's answer. The exact-match response
cache keys on the whole prompt, context included, so it still serves a verbatim
repeat. The check is in `baselith/core/services/llm/_semantic_scope.py`.

!!! tip "Multi-Tenant Isolation"
    All LLM caching mechanisms (both exact-match `TTLCache` and `SemanticLLMCache`) automatically namespace their keys with the current `tenant_id` to prevent cross-tenant data leakage.

### The embedder contract

`_compute_embedding()` accepts **either** flavour of embedder and dispatches on
the callable, not on convention:

| Embedder | How it is called |
| -------- | ---------------- |
| `async def encode(...)` — e.g. the production `baselith.core.nlp.CachedEmbedder` | Awaited directly |
| `def encode(...)` — e.g. a raw `SentenceTransformer` | Offloaded via `baselith.core.utils.concurrency.run_inference` |

Both paths are invoked as `encode(text, convert_to_numpy=True)`, and the result
is L2-normalized once at insert time so the similarity scan is a single
matrix-vector product. A custom `embedder=` must therefore accept that keyword
and return something `np.asarray` can consume.

!!! warning "Offload to the inference pool, not the default executor"
    A synchronous embedder goes to the **dedicated inference pool**
    (`run_inference`), never `run_in_executor(None, …)`. The default executor
    serves latency-critical short tasks; parking a multi-tens-of-milliseconds
    sentence-transformer forward pass there starves them. `run_inference` also
    propagates the caller's contextvars, so a span opened by the embedder nests
    under the request instead of starting a new trace — see
    [NLP › Where inference runs](nlp.md#where-inference-runs). Follow the same
    rule in any plugin that wraps a local model.

!!! danger "A swallowed embedding error is a silently dead cache"
    `set()` and `get_similar_with_score()` both wrap the embedding step in a
    broad `except` that logs at **warning** level and degrades to a no-op /
    miss. That is the right failure mode for a cache — but it means a
    misbehaving embedder produces a cache with a permanent 0% hit rate and no
    error anywhere. Watch `cache.stats["hit_rate"]` and the
    `Failed to compute embedding` warnings after swapping the embedder; a
    hit rate pinned at `0.0%` on repeated traffic means the embedding path is
    raising, not that the traffic is diverse.

---

## Single-Flight (stampede protection)

`baselith/core/cache/single_flight.py` coalesces concurrent cache-miss fills:

- **`SingleFlight`** — in-process: only the first caller for a key runs the
  factory; concurrent callers share the result (or exception). Wired into
  `LLMService.generate_response` miss handling, `SemanticLLMCache.get_or_compute`
  and `CachedEmbedder.encode`. Cancellation stays with the caller it hits: a
  cancelled waiter leaves the flight running for the owner and the other
  waiters, and a cancelled owner hands the flight to the first waiter, which
  runs its own factory instead of inheriting a cancellation it never asked for.
  The owner's failure is re-raised to the owner and delivered to the waiters;
  it is never left unread on the shared future, so asyncio does not log
  `Future exception was never retrieved` for it.
- **`RedisSingleFlight`** — **cross-worker**: elects one owner per key via a
  Redis `SET NX EX` lock; other workers poll with exponential backoff,
  re-reading the caller's cache via the `recheck` callable until the owner
  finishes or the lock TTL elapses. Release is **token-guarded** (Lua
  compare-and-delete) so a worker can never delete a lock another worker
  re-acquired after a TTL expiry. **Fail-open by design**: on Redis errors or
  timeout the waiter computes the value itself — an occasional duplicate
  upstream call, never a deadlocked request. When built from a URL it borrows
  the cache's shared bounded pool (`create_redis_client`, socket deadlines and
  health checks included) rather than opening a private unbounded client.
- **`LayeredSingleFlight`** — the composition of the two, and the class you
  should normally use.

## Connection pools

Every Redis client in `baselith/core/` comes from one of two shared registries, never
from a bare `Redis.from_url()`:

| Client | Factory | Registry keyed by |
| ------ | ------- | ----------------- |
| `redis.asyncio` | `create_redis_client()` | `(event loop, url, decode_responses)` |
| `redis` (sync) | `create_sync_redis_client()` | `(url, decode_responses, socket_timeout)` |

The asyncio registry is keyed by the **running event loop** as well.
`redis.asyncio` connections are bound to the loop that opened them, so a
single process-wide pool let a connection opened on a short-lived loop — an
`asyncio.run()` inside a worker thread — be handed to the serving loop, where
every command failed with `RuntimeError: Event loop is closed` and the failing
connection went straight back into the pool for the next caller. One stray
call poisoned the pool for the rest of the process. Each loop now gets its own
pool; pools whose loop has closed are dropped on the next request, and a call
outside any loop gets a loop-less pool of its own.

Both apply the same limits from the cache config: `max_connections`,
`health_check_interval`, `socket_timeout` and `socket_connect_timeout`. The
deadlines are the important half. redis-py sets **no** socket timeout by
default, so a Redis that accepts the connection and then stops answering
mid-command blocks the caller indefinitely while holding a pooled connection —
enough of those and the bounded pool is exhausted by callers that will never
return. The sync sites (graph, the A2A nonce ledger, the AP2 replay guard, the
synchronous rate limiter, the Redis scratchpad) each used to build their own
unbounded, deadline-free client.

`decode_responses` and the socket deadline are connection-level settings in
redis-py, which is why they are part of the key: two callers that disagree must
not share a pool, or one silently gets the other's settings. Pass
`socket_timeout` only when the component has its own budget — the graph client
does.

Closing a client never tears down the shared pool. redis-py only disconnects a
pool the client itself created (`auto_close_connection_pool`), so a component
closing its own handle cannot take the pool away from everyone else. Both
registries are drained on lifespan shutdown (`close_redis_pools()` and
`close_sync_redis_pools()`) so a rolling deploy releases server-side
connections promptly.

The two live in separate modules on purpose: `redis_cache` binds `Redis` and
`ConnectionPool` to the *asyncio* classes, and holding both meanings of those
names in one namespace invites returning a coroutine where a value was
expected.

---

### Why a distributed lock is not, by itself, coalescing

A lock gives **mutual exclusion**, not coalescing. The worker that *loses* the
lock still needs somewhere to get the value from; otherwise it waits and then
recomputes (no saving at all) or fails. The complete path is:

1. The **in-process layer** collapses this worker's N concurrent coroutines to
   one. Skipping it just moves the stampede off the backend and onto Redis:
   N coroutines racing for the lock, N-1 entering the polling path.
2. The **cross-worker layer** elects one worker out of W. The winner computes
   and **publishes** the value into the shared cache; the losers poll
   `recheck` — a read of that same shared cache — and return the winner's value.
   If the wait times out, a loser recomputes rather than failing.

The second layer is therefore only meaningful when the backing cache is
**genuinely shared**. Against a process-local store (a plain dict, `cachetools`)
the loser's `recheck` can never observe the winner's write, so it would pay the
polling latency and recompute anyway — strictly worse than plain in-process
coalescing. This is why `SemanticCache` and `LLMService`, whose caches are
process-local, deliberately stay on the in-process layer, while
`CachedEmbedder` opts in only when its resolved cache is a `RedisTTLCache`.

### Activation

Two independent conditions must hold, and **neither is the presence of a Redis
URL** — `CACHE_REDIS_URL` ships with a non-empty default while `CACHE_BACKEND`
defaults to `local`, so testing the URL alone would point a stock config at a
Redis that is not running:

| Condition | Why |
| --- | --- |
| `CACHE_CROSS_WORKER_SINGLE_FLIGHT=true` | Explicit opt-in — this adds a network round-trip to a hot cache-miss path. Default `false`. |
| The caller's cache is actually shared | What lets a losing worker read the winner's result. |

```python
from baselith.core.cache.single_flight import build_single_flight

# In-process only unless BOTH conditions hold.
sf = build_single_flight(shared_cache=isinstance(cache, RedisTTLCache))

value = await sf.do(
    cache_key,
    factory,                                  # computes AND publishes to cache
    recheck=lambda: cache.get(cache_key),     # how the loser gets the result
)
```

!!! warning "Fail-open, not fail-closed"
    If Redis is unreachable, coalescing degrades to the in-process behaviour and
    the request still succeeds. This is the opposite of the AP2 replay guard in
    `baselith/core/ap2/replay_guard.py`, which is deliberately fail-closed: there,
    a missing guard risks a double payment. Here the cost of a coordination
    failure is one extra LLM call, while the cost of failing closed would be an
    outage.

Deadlocks and orphan locks are bounded by construction: the lock always carries
a TTL (so a crashed owner is reaped), release is token-guarded compare-and-delete,
and the owner releases in a `finally` so a raising factory frees the lock
immediately instead of leaving the next caller to wait out the TTL.

---

## Cache Protocol

Caches conform to the `CacheProtocol` family in `baselith/core/cache/protocols.py`.
The base `CacheProtocol` defines the core async surface; `TTLCacheProtocol`
adds a `ttl` argument to `set`, and `BatchCacheProtocol` adds bulk ops:

```python
from baselith.core.cache import CacheProtocol

# CacheProtocol (base):
async def get(key) -> Optional[V]: ...
async def set(key, value) -> None: ...
async def delete(key) -> None: ...
async def clear() -> None: ...

# BatchCacheProtocol adds:
async def get_many(keys) -> list[Optional[V]]: ...
async def set_many(items) -> None: ...
```

There is no `exists` method on the protocol. This typing lets you swap
implementations without changing business logic:

```python
# Swap from in-memory to Redis behind the same protocol
from baselith.core.config import get_storage_config
from baselith.core.config.cache import get_redis_cache_config

cache: CacheProtocol = (
    RedisTTLCache(create_redis_client(get_redis_cache_config().url))
    if get_storage_config().cache_backend == "redis"  # CACHE_BACKEND
    else TTLCache(ttl=300)
)
```

!!! tip "LLM response caching order"
    `LLMService` checks its caches in this order: the **exact-match** in-process
    `TTLCache` (`LLM_ENABLE_CACHE`) → the **semantic** in-process
    `SemanticLLMCache` (opt-in, `SEMANTIC_CACHE_ENABLED`) → **LLM inference**.
    Both LLM tiers live in worker memory; there is no Redis tier for LLM
    responses. Redis backs other layers — the chat response/pre-check/rerank
    caches under `CACHE_BACKEND=redis`, the embedding and vector-search
    caches.
