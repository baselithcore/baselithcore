# Benchmarks

Everything here runs **offline, without Redis or Postgres**, from the repository
root. Wall-clock numbers are single-machine and indicative; the **counts** are
deterministic, and those are what the bench budget gates.

| Question | Run | Deterministic part |
| -------- | --- | ------------------ |
| What do the hot primitives cost? | `python benchmarks/run.py` | - |
| What does it cost to import / start? | `python -m benchmarks.imports`, `python -m benchmarks.startup` | modules, heavy SDKs, threads |
| What does one request cost? | `python -m benchmarks.http_bench` | log records, spans, Redis round trips, DB calls, audit events, thread hops, model calls |
| Did a change make any of that grow? | `python scripts/check_bench_budget.py` | all of the above, against `baseline.json` |

Run the modules with `-m` from the repository root (`python benchmarks/x.py`
also works; every entry point puts the root on `sys.path`). Nothing in this
directory is named after a standard-library module on purpose: a file called
`http.py` here would shadow `http` for every script in the directory.

## Microbenchmarks: `run.py`

```bash
python benchmarks/run.py             # human-readable table
python benchmarks/run.py --markdown  # Markdown table (for docs)
python benchmarks/run.py --json      # machine-readable
python benchmarks/run.py --only workflow
```

| Operation | Why it's hot |
| --------- | ------------ |
| Prompt render (`{{var}}`) | Every templated LLM call |
| Scope match (wildcard) | Every authorized request |
| Webhook HMAC sign | Every webhook delivery |
| Cursor paginate | Every list endpoint page |
| Per-tenant key derive (HKDF) | Per-tenant field encryption setup |
| Field encrypt+decrypt (AES-GCM) | Encryption-at-rest read/write |
| JSON codec vs stdlib `json` | Response serialization |
| Event stream append+read+ack (in-memory) | The durable event log's consumer-group contract, on a full 10,000-record log |
| Webhook outbox enqueue+claim+complete (in-memory) | The webhook relay's queue |
| Workflow step, no-op node (durable and not) | The executor's per-step overhead, with and without a checkpoint write |

The RQ task queue behind `baselith.core.task_queue` has no in-memory backend, so
"enqueue then dequeue" is measured on the two in-memory queues the core ships
with a pluggable backend (the event stream and the webhook outbox).

Each case runs a warm-up call, then a fixed iteration count timed with
`time.perf_counter`; throughput is `operations / elapsed`. Run-to-run variance is
a few percent: use the numbers for relative comparison and regression spotting,
not as absolute guarantees.

## Cold start: `startup.py`, `imports.py`

```bash
python -m benchmarks.startup --pretty              # JSON + a table of lifespan steps
python -m benchmarks.startup --provider openai     # a deployment on OpenAI
python -m benchmarks.imports                       # modules per entry point
python -m benchmarks.imports "import baselith.core.agent"
```

`startup` boots the app in a fresh interpreter (`POSTGRES_ENABLED=false`, empty
Redis URL, `APP_ENV=development`, a scratch working directory and a scrubbed
environment) and reports the factory import, `create_app()`, the lifespan broken
down per step (found by introspection, so a renamed step does not blind it),
RSS at ready, thread count, and which heavy SDKs (`openai`, `anthropic`, `torch`,
`transformers`, `sentry_sdk`, `playwright`, `tiktoken`, `qdrant_client`, `grpc`,
`boto3`, `google`, `numpy`, `opentelemetry`) a started deployment holds.

## A request: `http_bench.py`

```bash
python -m benchmarks.http_bench             # JSON: p50/p99, TTFT, tokens/s, counts
python -m benchmarks.http_bench --markdown  # one table
python -m benchmarks.http_bench --counts    # counts only, ~2 s (what the gate runs)
python -m benchmarks.http_bench --profile chat   # 200 requests under pyinstrument/cProfile
```

The app runs through its real ASGI stack and a real lifespan with **no socket**.
Cases: `health`, `authed` (API key), `unauth_401`, `bad_key_401`, `chat`
(`POST /v1/chat`, a unique query each time so it costs a model call),
`chat_cached` (the same query repeated, each time in a new conversation, so
the answer cache serves it) and `chat_stream`
(`POST /v1/chat/stream`: TTFT = first SSE `data:` frame, tokens/s = the stub's
`tokN` words delivered after that frame per second, total).

What is real and what is a stand-in:

* **Real**: the middleware stack, auth, the rate limiter, the orchestrator, the
  RAG handler, the answer and embedding caches, and the OpenAI provider path
  (the `openai` SDK over HTTP) - configured through `LLM_PROVIDER=openai` and
  `LLM_API_BASE`, not through a new provider.
* **Stand-in, in-process** (`_fake_redis.py`): Redis. Every command is answered
  from a dict and counted with the project frame that issued it. A *round trip*
  is one command outside a pipeline or one pipeline `execute`.
* **Stand-in, in-process** (`_retrieval.py`): the embedding model, the
  cross-encoder and vector search - five canned 1,000-character passages. They
  sit behind seams the code documents (`nlp.models._model_classes`,
  `VectorStoreService.search`). A chat number says what the *framework* costs
  around retrieval and generation, not what Qdrant or an embedding model do.
* **Stub server** (`fake_llm.py`): an OpenAI-compatible `chat/completions`
  server with a deterministic token count and inter-token delay.
* **Off**: telemetry, Sentry, quotas and plugin integrity verification
  (`BASELITH_SKIP_INTEGRITY_CHECK=true`, so a plugin edited since it was last
  signed does not stop the probe). Their cost is not in these numbers; the
  scrubbed environment is `benchmarks/_env.py::base_environment`.

The counters (`_counters.py`) patch the seams before the app is imported:
`logging.Logger.handle` (log records, and which loggers), the core tracer and the
OpenTelemetry tracers (spans), `loop.run_in_executor` and `anyio.to_thread`
(thread hops), psycopg `execute` (DB calls), `AuditLogger.log_event` (audit
events) and the Redis stand-in. `modules_imported` in `first_request` is the cost
the *first* user pays for lazy imports.

## The ratchet: `baseline.json`

`scripts/check_bench_budget.py` measures the deterministic counts and compares
them with `benchmarks/baseline.json` (pre-push hook `bench-budget`):

```bash
python scripts/check_bench_budget.py             # the gate
python scripts/check_bench_budget.py --report    # every metric against its baseline
python scripts/check_bench_budget.py --tighten   # lock in what shrank
python scripts/check_bench_budget.py --tree DIR  # measure another checkout
```

A count above its baseline fails; one below it passes and says to `--tighten`.
There is no flag that absorbs growth - `--tighten` only lowers values and adds
metrics that are not baselined yet, and refuses to write while anything is over.
Raising a number is a hand edit of `baseline.json` that a reviewer reads.

## Methodology and caveats

Numbers are **single-machine and indicative**. Run-to-run variance is a few
percent on a quiet machine and much more on a loaded one - do not compare a run
made while a build is running with one made on an idle laptop. Reproduce on your
own hardware before quoting. Use `BENCH_TREE=/path/to/other/checkout` to point
the probes at a different copy of `baselith` (a before/after comparison against a
pristine tree) while keeping this harness.
