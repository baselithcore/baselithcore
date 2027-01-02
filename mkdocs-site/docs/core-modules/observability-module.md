# Observability

The `baselith/core/observability/` module provides structured logging, OpenTelemetry-compatible distributed tracing, Prometheus metrics, audit logging, and a thread-safe telemetry collector — all wired together with zero external dependencies required (graceful degradation when optional packages are absent).

## Module Structure

```txt
baselith/core/observability/
├── logging/      # Structured logging (structlog / stdlib fallback) + trace↔log correlation
│                 #   _processors.py: structlog processors + trace/request context stamped on every record
│                 #   _sinks.py: add_log_sink — extra JSON sinks behind the listener (loaded on first use)
│                 #   _url_filter.py: masks the URLs httpx / httpcore log
│                 #   _forked.py: logging in a job's process; no line is being written while a worker forks
├── url_masking.py # mask_url, mask_urls_in_text: URLs made safe for a log line or an identity
├── tracing.py    # Tracer API (homegrown spans bridged into the OTel SDK)
├── span_exporters.py # Where homegrown spans go (console / memory / OTel bridge)
├── span_sink.py  # In-process fan-out of completed spans (dashboards, tests)
├── span_bridge.py    # OTel SDK SpanProcessor feeding the span sinks
├── otel.py       # OpenTelemetry backbone — providers, sampling, OTLP, shutdown
├── otel_exporters.py        # OTLP protocol selection (gRPC / HTTP) + endpoint shaping
├── otel_logs.py             # LoggerProvider — log records exported over OTLP
├── otel_log_records.py      # structlog record → OTel log data model (loaded when log export starts)
├── otel_swap.py             # Swappable span pipeline: re-setup after shutdown
├── otel_instrumentation.py  # what gets instrumented, and the propagators
├── openinference.py  # Opt-in OpenInference attributes on LLM spans (Phoenix/Arize)
├── agent_spans.py    # Agent-attributed spans (OTel GenAI: invoke_agent / execute_tool), run steps, trace links
├── genai_semconv.py  # OTel GenAI attribute names, one place (+ deprecation aliases)
├── telemetry.py  # Thread-safe event counters + Prometheus export
├── metrics.py    # Prometheus metrics definitions
├── _deprecated_metrics.py  # never-emitted metrics, registered on first (warned) access
├── _llm_error_metric.py    # mas_llm_errors_total, counted when an exception leaves an LLM span
├── _runtime_stats.py       # scrape-time gauges: DB pool, circuit breakers, routed event bridges (loaded on first scrape)
├── audit.py      # AuditLogger — typed audit events to pluggable sinks
├── self_modify.py  # audit_self_modification — one record shape for self-modifications
├── cache.py      # Observability cache helpers
├── health.py     # CachedHealthCheck — TTL-cached health aggregation
├── sentry.py     # Sentry integration (the SDK is imported only when a DSN is set)
├── _multiproc.py # PROMETHEUS_MULTIPROC_DIR housekeeping: create, clear at start, reap dead workers' gauges
├── _multiproc_compact.py # a queue worker folds the metric files of its finished jobs into one set
├── _scrape_credential.py # METRICS_USERNAME / METRICS_PASSWORD, compared for the API's and the worker's /metrics
├── _span_drops.py # counts the spans that never reached the collector
└── setup.py      # Logging/observability bootstrap
```

---

## Structured Logging

BaselithCore uses `structlog` as its primary logging engine, providing clean, searchable JSON output in production and high-quality, colorized text output in development.

### Unified Logging Pipeline

The framework implements a **Unified Logging Pipeline** that bridges standard Python `logging` (used by libraries like Uvicorn and FastAPI) with the `structlog` processor chain. This ensures consistent formatting, timestamps, and context injection across the entire stack.

```mermaid
graph TD
    subgraph Input["Log Sources"]
        SL[structlog.get_logger]
        UL[uvicorn/fastapi/stdlib]
    end

    subgraph Pipeline["Unified Processor Pipeline"]
        PF[structlog.stdlib.ProcessorFormatter]
        PC[Processor Chain: Timestamps, Levels, Context]
    end

    subgraph Output["Renderers"]
        CR[ConsoleRenderer / rich]
        JR[JSONRenderer]
    end

    SL --> PC
    UL --> PF
    PF --> PC
    PC --> CR
    PC --> JR
```

### Usage

Always use the framework-provided `get_logger` to ensure logs are correctly processed:

```python
from baselith.core.observability.logging import get_logger, bind_context

# Get a module-level logger
log = get_logger(__name__)

# Structured key-value logging
log.info("Request received", user_id="u-123", action="check_balance")

# Bind context for request-scoped metadata
with bind_context(request_id="req-456"):
    log.info("Processing")   # Automatically includes request_id
```

### Technical Implementation

- **ProcessorFormatter**: one structlog `ProcessorFormatter` renders both origins — a structlog event dict arrives as the record's message, a foreign (stdlib) record goes through the pre-chain first. Both carry a timestamp: structlog entries are stamped on the calling thread, at the moment they are logged, not when the listener renders them.
- **Uvicorn Hijacking**: During startup, Uvicorn loggers are reconfigured to propagate to the root logger, clearing their default handlers to prevent duplicated or mismatched logs.
- **Rich Integration**: In development mode, `rich` is used for high-fidelity tracebacks and colorized output.
- **Non-blocking hand-off (`QueueHandler` + `QueueListener`)**: The root logger's handler is a `QueueHandler`; the blocking write — structlog rendering, JSON serialization, and stream I/O — runs on a dedicated `QueueListener` thread, not on the caller. This keeps every `logger.info()` off the event loop's critical path (the render+write would otherwise run synchronously inside the request, most costly under `LOG_JSON=true`). `configure_logging()` stops any prior listener before re-mounting (no thread leak on re-init) and registers an `atexit` flush so buffered records are written on shutdown. The handler is a small `QueueHandler` subclass that passes a structlog record across the queue **unformatted**: the stock `prepare()` stringified the event dict on the caller and the formatter parsed it back with `ast.literal_eval`, which cost a second pass per entry and dropped any line carrying a value whose `repr` is not a Python literal — a `UUID`, a `Path`, an exception — with a `--- Logging error ---` on stderr instead.
- **Extra sinks (`add_log_sink`)**: `add_log_sink(handler)` puts a handler of your own behind the same listener, with a JSON `ProcessorFormatter` that runs the same pre-chain as the console: one JSON object per line, redacted and correlated, written off the event loop. The handler's own level still applies. It returns `True` when the handler joined the pipeline; when there is no pipeline yet (structlog absent, or `configure_logging()` not run) the handler is attached to the root logger as it is and it returns `False`. The file sink `ensure_logging_configured()` installs (`BASELITH_LOG_DIR/app.log`) goes through it, so that file holds JSON lines — before, a plain `%(message)s` formatter wrote the event dict's Python `repr` (single quotes, `UUID(...)`) that no log shipper parses, with a blocking `write()` on the caller.

```python
import logging

from baselith.core.observability.logging import add_log_sink

handler = logging.FileHandler("/var/log/baselith/warnings.jsonl")
handler.setLevel(logging.WARNING)
add_log_sink(handler)
```

---

## Distributed Tracing (OpenTelemetry)

Tracing is built on the **OpenTelemetry SDK**. `baselith/core/observability/otel.py` is
the single source of truth for provider configuration; the `Tracer` API in
`tracing.py` is an ergonomic wrapper whose spans are **bridged into the OTel
SDK** so they reach the collector alongside auto-instrumentation spans.

```python
from baselith.core.observability.tracing import get_tracer

tracer = get_tracer("my-service")

# Context manager creates a span — mirrored to a real OTel span when telemetry
# is enabled, so it shows up in Jaeger/Tempo nested under the request span.
with tracer.start_span("retrieve-documents") as span:
    span.set_attribute("query", user_query)
    span.set_attribute("top_k", 40)

    docs = await vectorstore.search(user_query)

    span.set_attribute("docs_found", len(docs))
    # Span closes automatically — status set to OK (ERROR on exception)
```

`tracer.current_span` — and therefore the parent a nested `start_span()`
picks up — is a `ContextVar`, so it is tracked per task and thread and
concurrent requests never nest under each other's spans. Without the OTel
SDK the same tracer feeds the in-process span sink, so this is also what
keeps a live trace viewer's waterfalls separate under load.

That variable is **one per process, shared by every tracer**, not one per
tracer instance. `get_tracer(name)` hands out a tracer per name and each
subsystem asks for its own — `agent`, `llm-service`, `embedding-service`,
`prompt-registry` — so a per-tracer variable would isolate the parent
lookup by name and make every span the root of its own single-span trace.
Sharing it is what lets a span opened under another tracer's span remain
its child, and what lets an agents map attribute a model call to the agent
that made it.

### Database errors on a span

A span that ends on an exception normally records the exception's message, and
the bridged OTel span an `exception` event with the message and the stack trace.
A database driver's message quotes the row it refused (`Key (email)=(…) already
exists`), and a tracing backend is read, kept and erased on other terms than the
database. So when the exception is a database error, or was raised from or
while handling one (`baselith/core/observability/_span_errors.py`), the span
carries the class and the SQLSTATE only:

| | Any other exception | A database error in the chain |
| --- | --- | --- |
| Status description, `exception` event message | `str(exc)` | `UniqueViolation (SQLSTATE 23505)`: the class of the exception that reached the span and the code of the database error (`(database)` when the driver gave no code) |
| OTel span | `record_exception(exc)`: message and stack trace | `error.type` set to the class name; no exception event |

A database error is an exception with a string `sqlstate`, or one defined by
`psycopg`, `psycopg2`, `psycopg_pool` or `asyncpg`; the chain is the one a
printed traceback shows (`raise ... from`, or the exception being handled),
followed for eight links. An exception of your own raised from a driver error
is treated the same way: its message is not exported either. Logs are not affected: the message
is logged as before, through [log masking](#log-masking).

### Model provider errors on a span

A provider's SDK puts the body of the response in its exception, and a server may
quote the prompt or a header in it. The framework's own LLM errors name the failure
without that text, but a stack trace prints the SDK's error under them. So when an
error of `anthropic`, `openai`, `google`, `ollama`, `huggingface_hub` or `botocore` is
in the chain, the span says what failed (the class, and the HTTP status when there is
one), `error.type` holds the class name, and no exception event is exported.

### The OTel backbone (`otel.py`)

`setup_telemetry()` installs, **idempotently**:

- A rich **`Resource`**: `service.name`, `service.version`,
  `service.namespace`, `service.instance.id` (`host:pid`) and
  `deployment.environment`.
- A **`TracerProvider`** with a `ParentBased(TraceIdRatioBased)` sampler driven
  by `TELEMETRY_TRACES_SAMPLE_RATE`, exporting via **OTLP**
  (`BatchSpanProcessor`) — but only when `TELEMETRY_OTEL_ENDPOINT` is set. Left
  empty, the provider and the instrumentation are still installed and spans
  still reach in-process consumers through the sink bridge; they simply do not
  leave the process. Attaching an exporter to an endpoint nothing listens on is
  the worst of both worlds: no trace backend *and* a retrying gRPC exporter
  burning CPU on every batch.
- An optional **`MeterProvider`** (`TELEMETRY_METRICS_ENABLED=true`) pushing
  OTel-native metrics over OTLP — independent of the Prometheus `/metrics`
  scrape, which is always available. Nothing in the framework records through
  the OpenTelemetry metrics API, so the push carries the instrumentors' own HTTP
  metrics only; none of the Prometheus series reaches it. To ship those over
  OTLP, scrape `/metrics` with a Collector (see
  [Observability › Metrics over OTLP](../advanced/observability.md#metrics-over-otlp)).
- An optional **`LoggerProvider`** (`TELEMETRY_LOGS_ENABLED=true`, see
  "Log export over OTLP" below) shipping log records as the third signal, on
  the same `Resource` as traces and metrics.
- **Auto-instrumentation** for FastAPI, HTTPX and Redis. SQL statements get
  spans from the framework's own cursors with `TELEMETRY_DB_SPANS_ENABLED=true`
  (see [Database](db.md#sql-spans-telemetry_db_spans_enabled)); with it off,
  `opentelemetry-instrumentation-psycopg` is used if you install it yourself (no
  extra pulls it in) — the
  *what* and *how* of it living in `otel_instrumentation.py`, so
  `otel.py` keeps to provider configuration. The FastAPI instrumentor skips `/health`, `/health/ready` and
  `/metrics` (anchored regexes, so a route merely *containing* "health" is
  still traced): probes and scrapes hit every pod every 10–30 s and carry no
  user work, so tracing them was pure exporter/collector cost. Setting the
  SDK's own `OTEL_PYTHON_FASTAPI_EXCLUDED_URLS` (or `OTEL_PYTHON_EXCLUDED_URLS`)
  replaces that default rather than adding to it. The per-message ASGI
  `receive`/`send` sub-spans are dropped too — they triple span volume and
  carry nothing a reader wants; set `BASELITH_OTEL_ASGI_SUB_SPANS=true` to
  keep them when debugging ASGI streaming itself. The URL on an HTTPX span is
  masked like the one in the logs (see
  [URLs on spans](#urls-on-spans)).
- The **W3C TraceContext + Baggage** composite propagator for cross-service
  context propagation.

`shutdown_telemetry()` (called on lifespan shutdown, plus an `atexit` safety
net registered once per process) flushes the batch processors so no
spans/metrics are lost on exit.

Setting telemetry up again after a shutdown in the same process (an app whose
lifespan runs twice, a test suite) works for traces. OpenTelemetry lets the
global `TracerProvider` be set only once per process and refuses to replace it,
so the provider built by the first setup is kept and each later setup swaps
fresh exporters in behind it (`otel_swap.py`). The **resource and sampler of
the first setup stay in force**. OTLP metric push cannot be re-armed that way —
a `MeterProvider`'s readers are fixed at construction — so a second setup logs
a warning and leaves OTel metrics off (the Prometheus scrape is unaffected).

!!! warning "Instrumentation is wired in `create_app()`, not in the lifespan"
    The FastAPI instrumentation works by wrapping `build_middleware_stack`, and
    Starlette builds that stack **lazily, on the first call into the app** — and
    the lifespan message is itself that first call. Instrumenting from the
    lifespan therefore patched a function that would never run again: telemetry
    logged itself as enabled and not one HTTP server span was produced. So
    `create_app()` calls `setup_telemetry(app=app)` after the last
    `add_middleware()`, which both fixes the ordering and makes the OTel span
    wrap the whole stack, measuring true end-to-end latency. The lifespan still
    calls it — idempotent, and it covers entrypoints that build the app
    differently — and finds the work already done.

### OTLP protocol: gRPC or HTTP (`otel_exporters.py`)

`TELEMETRY_OTEL_PROTOCOL` selects the wire protocol for **all three signals**;
the OpenTelemetry specification's own `OTEL_EXPORTER_OTLP_PROTOCOL` is accepted
as an alias, so a sidecar or chart that already sets it is honoured without a
Baselith-specific variable.

| Value | Default port | When |
| --- | --- | --- |
| `grpc` (default) | 4317 | A collector's `otlp` receiver on the same network. |
| `http/protobuf` | 4318 | A collector's `otlphttp` receiver, a vendor ingest endpoint, or anything behind an L7 proxy that will not forward HTTP/2 trailers. |

The two protocols do not take the same URL. gRPC takes the collector root;
HTTP takes a **per-signal path** (`/v1/traces`, `/v1/metrics`, `/v1/logs`) and
the SDK appends it only for endpoints read from the environment — an explicit
endpoint is used verbatim. `otel_exporters.signal_endpoint()` therefore appends
the path when it is missing, so `TELEMETRY_OTEL_ENDPOINT=http://collector:4318`
works for every signal. An endpoint that already spells a path out is left
alone. An unsupported protocol name warns and falls back to gRPC rather than
failing the boot; `http/json` is a valid value in the specification but the
Python SDK ships no exporter for it, so it counts as unsupported.

### Log export over OTLP (`otel_logs.py`)

`TELEMETRY_LOGS_ENABLED=true` installs a `LoggerProvider` and attaches its
handler to the root logger, so log records leave the process over OTLP as the
third signal — **in addition to**, never instead of, the stdout logging that
`kubectl logs` shows and that is the only thing left when the collector is
down.

The correlation data was already being produced: the `add_otel_context`
processor stamps `trace_id`/`span_id` on every entry. What changes is that the
backend receives those as structured fields it already understands, instead of
having to re-parse them out of a scraped file through a second storage path.

The handler comes from `opentelemetry-instrumentation-logging`, a dependency of the
core: the SDK deprecated its own and dropped it in 1.46. Releases before and after
that one both work.

The exporter's handler maps a structlog record onto the OpenTelemetry log data
model (`otel_log_records.py`) rather than shipping the event dict as one body:

| Data model field | Filled from |
| --- | --- |
| Body | The event text (`log.info("…")`'s first argument) |
| Severity, timestamp, scope, trace context | The record itself — `level`, `timestamp`, `logger`, `trace_id`, `span_id` and `trace_flags` are not repeated as attributes |
| Attributes | One per bound field (`user_id`, `request_id`, …). Values are coerced to an OTLP scalar or a list of scalars, anything else to its string, and cut at **4096** characters (`MAX_ATTRIBUTE_CHARS`) so a bound prompt or SQL text cannot turn one line into a megabyte of export. A field named like a stdlib `LogRecord` attribute (`name`, `msg`, …) is namespaced `baselith.<key>` |
| `exception.type`, `exception.message`, `exception.stacktrace` | The rendered traceback, when the line carries one |

structlog's plumbing (`_logger`, `_name`) and the correlation stamps described
under *Log ↔ trace correlation* below are dropped, and so is
the `request_id` filler `-` of a record logged outside any request. The shaping
works on a copy: the console and file sinks render the original record.

Two loops the bridge is careful about:

- **Self-logging.** The exporter's transport (gRPC, urllib3) and the OTel SDK
  log through the same root logger; unfiltered, one failed export logs a
  warning, which becomes a record, which is queued for export, which fails.
  Records from those loggers are dropped **from the OTLP sink only** — they
  still reach stdout, where a human can see them.
- **Shutdown re-entrancy.** The handler is detached from the root logger before
  the provider flushes, so nothing queues into a processor that is mid-flush.
  `shutdown_telemetry()` does this first, ahead of the tracer and meter
  providers.

### Which plugin spent the tokens

Every LLM span also carries `baselith.plugin`, naming the plugin the call was
made on behalf of. The value comes from the plugin context, which is bound
already: the plugin-context middleware sets it for every request routed to a
plugin, and the orchestrator sets it around an intent dispatch. A call outside
any plugin — a core route, a background job, a script — omits the key rather
than guessing.

That one attribute is what lets a reader answer "who spent this" from the span
stream alone, without the caller threading an identifier through by hand. It
matters most for the plugins the orchestrator never sees: a plugin that owns its
routes and calls the model directly registers no intent and emits no agent span,
so before this its work was attributable to nobody.

Attribution is best-effort and never fails a completion: if the context cannot
be read, the span simply omits the key.

### GenAI semantic conventions (`genai_semconv.py`)

Every LLM and embedding span takes its `gen_ai.*` keys from
`baselith/core/observability/genai_semconv.py`, which tracks the
[OpenTelemetry GenAI semantic conventions](https://github.com/open-telemetry/semantic-conventions-genai)
(`docs/registry/attributes/gen-ai.md`; the GenAI conventions left the core
`semantic-conventions` repository after v1.41). The attributes the LLM service
writes on a `chat {model}` span:

| Attribute | Type | Meaning |
| --------- | ---- | ------- |
| `gen_ai.operation.name` | string | `chat` (`embeddings` on embedding spans) |
| `gen_ai.provider.name` | string | Well-known value where one exists — see below |
| `gen_ai.request.model` | string | Model requested |
| `gen_ai.response.model` | string | The model id as the provider returned it (`gpt-4o-2024-08-06` for a request to `gpt-4o`); absent when the provider does not say |
| `gen_ai.baselith.serving_model` | string | The configured model of the stage that answered, which a fallback chain can change; costs are booked under it |
| `gen_ai.request.temperature` / `gen_ai.request.max_tokens` | double / int | When set |
| `gen_ai.usage.input_tokens` | int | **All** prompt tokens, cache reads and cache writes included |
| `gen_ai.usage.output_tokens` | int | Completion tokens |
| `gen_ai.usage.cache_read.input_tokens` | int | Subset of input served from the provider cache (when non-zero) |
| `gen_ai.usage.cache_write.input_tokens` | int | Subset of input written to the provider cache (when non-zero) |
| `gen_ai.response.finish_reasons` | string[] | Provider stop reason, e.g. `["end_turn"]` |

Provider values: `anthropic`, `openai`, `gcp.gemini` (Gemini API),
`aws.bedrock` and `gcp.vertex_ai` — the latter two also when Claude is served
through `LLM_ANTHROPIC_BACKEND=bedrock|vertex`, because the spec names the
endpoint reached rather than the model vendor. Providers with no well-known
value (`ollama`, `vllm`, `huggingface`, `sentence_transformers` for local
embeddings) report their lowercase name, which the spec allows. Embeddings
bought from an OpenAI-compatible API report `openai`.

Vision and image generation calls run in a span of the same shape: a vision call
is `chat {model}`, an image is `generate_content {model}`.

`gen_ai.usage.input_tokens` on the span is the spec total. The internal
`Usage` record keeps *fresh* input separately, and pricing, `LoopBudget`, the
tenant ledger and `gen_ai_client_cost_usd_total` still price each bucket at its
own tier — only the span view is summed. Everything app-specific stays under
`gen_ai.baselith.*`.

The `gen_ai_client_*` Prometheus metrics label the provider as
`gen_ai_provider_name`, with the same values.

!!! warning "Deprecated names"
    Renamed keys are **dual-emitted for one deprecation window** so existing
    dashboards keep working; they carry the same value as their replacement and
    will stop being emitted in a future minor release.

| Deprecated | Replacement | Status |
| ---------- | ----------- | ------ |
| `gen_ai.system` | `gen_ai.provider.name` | Dual-emitted on spans |
| `gen_ai.usage.cache_creation.input_tokens` | `gen_ai.usage.cache_write.input_tokens` | Dual-emitted on spans |
| `gen_ai.usage.cache_read_tokens` | `gen_ai.usage.cache_read.input_tokens` | Removed (was never a spec name) |
| `gen_ai.usage.cache_write_tokens` | `gen_ai.usage.cache_write.input_tokens` | Removed (was never a spec name) |
| `gen_ai.response.finish_reason` (string) | `gen_ai.response.finish_reasons` (string[]) | Removed |
| Prometheus label `gen_ai_system` | `gen_ai_provider_name` | Renamed in place |

Two semantic changes come with it: span `gen_ai.usage.input_tokens` now
*includes* cached tokens (it used to be fresh input only), and the
Prometheus label rename means a query on `gen_ai_system` returns nothing.
Bridge an old query until it is rewritten:

```promql
label_replace(
  sum by (gen_ai_provider_name) (rate(gen_ai_client_cost_usd_total[5m])),
  "gen_ai_system", "$1", "gen_ai_provider_name", "(.*)"
)
```

### OpenInference enrichment (`openinference.py`)

The LLM service spans carry OTel `gen_ai.*` semantic-convention attributes.
OpenInference-based LLM-observability backends (Arize Phoenix and friends) key
on their own attribute names instead. `openinference_llm_attributes()` emits
those attributes onto the **same** spans, so pointing the existing OTLP
exporter (`TELEMETRY_OTEL_ENDPOINT`) at such a backend needs **no second
telemetry pipeline**. Two independent opt-in switches:

| Env var | Adds to each LLM span |
| ------- | --------------------- |
| `BASELITH_OPENINFERENCE_ENABLED` | `openinference.span.kind=LLM`, `llm.model_name`, `llm.provider`, `llm.token_count.prompt` / `.completion` / `.total` |
| `BASELITH_OPENINFERENCE_CAPTURE_CONTENT` | `input.value` / `output.value` — prompt and completion text, truncated to `MAX_CONTENT_CHARS = 4096` |

Content capture is a **separate** switch because it is a privacy decision,
never an observability default: prompts routinely carry user PII, and span
storage outlives the request. On streaming spans only the prompt side is
captured — the completion text is not retained chunk-by-chunk.

The wiring lives in `baselith/core/services/llm/_generation.py` and `_streaming.py`
(see [Services › OpenInference span enrichment](services.md#openinference-span-enrichment-phoenixarize));
`openinference_llm_attributes()` returns `{}` when the switch is off, so the
disabled cost is one env check.

Spans normally leave the process for an OTLP collector, which makes them
invisible to anything running **inside** the app — a live dashboard, a debug
endpoint, a test harness — unless a backend is deployed. `span_sink.py` adds
the missing fan-out, mirroring the `register_token_sink` pattern of the LLM
layer:

```python
from baselith.core.observability.span_sink import SpanRecord, register_span_sink

def collect(record: SpanRecord) -> None:
    # provider-neutral: same shape whether the SDK or the homegrown tracer
    # produced the span (epoch-second times, plain attribute dict)
    print(record.name, record.duration_ms, record.status)

register_span_sink(collect)
```

Guarantees:

- **Late registration works** — sinks are resolved at emit time, so a consumer
  registered after boot still sees every subsequent span.
- **Best-effort** — a raising sink never breaks the traced operation, and with
  no sink registered the cost is a single boolean check (`has_span_sinks()`).
- **Never duplicated** — with the OTel SDK installed, the bridge processor in
  `span_bridge.py` (attached to the `TracerProvider`, so auto-instrumented
  FastAPI/HTTPX/Redis/psycopg spans are included) is the producer; without the
  SDK, the homegrown `Tracer` emits directly. Exactly one path is ever active.
- **Observation, not interception** — an OTLP export configured on the same
  deployment is unaffected; both destinations run side by side.

Sinks receive raw instrumentation attributes: redact and truncate them before
retaining or displaying anything.

### Agent attribution (`agent_spans.py`)

Every other span says *what* happened — a chat completion, an HTTP call, a skill
activation — but not **which agent was running** when it happened. Without that,
a trace can show a slow multi-agent answer while leaving you to guess which
agent owned the slow part, and a topology of "who calls whom" cannot be built
from the span stream at all.

`agent_spans.py` closes the gap with two context managers that stamp a unit of
agent work with the OpenTelemetry GenAI semantic conventions, so semconv-aware
backends (Langfuse, Phoenix, Datadog LLM Observability, a plain OTel collector)
light up on the same data any in-house reader uses.

```python
from baselith.core.observability.agent_spans import agent_span, tool_span

with agent_span("researcher", plugin="my_plugin", kind="handler"):
    with tool_span("web_search"):
        results = await search(query)
```

| Attribute | Value |
| --- | --- |
| `gen_ai.operation.name` | `invoke_agent` (agents) or `execute_tool` (tools) |
| `gen_ai.agent.name` | Display name |
| `gen_ai.agent.id` | Stable id, `<plugin>:<name>` — `core:<name>` when unowned |
| `gen_ai.tool.name` | Tool name, on tool spans only |
| `baselith.agent.kind` | Producing seam: `handler`, `swarm`, `crew`, `workflow`, `tool` |
| `baselith.agent.parent` | The enclosing agent's id |
| `baselith.plugin` | Owning plugin |
| `baselith.run.id` | The run, on every span opened while one is bound: agent, step, tool and model spans |
| `baselith.run.error_code` | Why the run, or the step, failed (below) |
| `baselith.step.category` | Category the [checkpoint step](orchestration.md#durable-checkpointing-resume) was recorded under |
| `baselith.step.scope` | The unit of work the step belongs to, such as `tot:b2e5ff103b77:0` |
| `baselith.step.cursor` | Position of the step in this pass of the run |

**Span names are few.** Two different questions give the same names, so a backend
can group by them. A unit of work is identified by a hash of what it works on, and
that hash is in `baselith.step.scope`, not in the name. A checkpoint step is
`execute_tool <tool>` only when it is a tool call; a model turn, a thought or a crew
task is `step <name>`, with `baselith.agent.kind` set to `step`, so it does not count
as a tool. A swarm agent whose name a model made up is `invoke_agent dynamic`, and
its name is in `gen_ai.agent.name`.

**A failed run marks its agent span.** The status is `ERROR`, and
`baselith.run.error_code` and the status text hold one of the codes
`budget_exceeded`, `provider_unavailable`, `input_blocked`, `invalid_request` and
`run_failed`, or the code the handler returned. It makes no difference whether the
handler raised or returned the failure, and the span stays open until the run is
recorded, so an answer the output guard withheld or a final save that failed is on
it too. Agent and `step` spans carry no message and no stack trace: the log has
them, with the same `trace_id` and `run_id`. A run that pauses for an approval, is
cancelled or is handed over by a draining process did not fail, and its span says so.

**A resumed run links to the trace it left.** The checkpoint keeps the `traceparent`
of the last attempt. The next one runs in its own trace, minutes or days later, and
its agent span carries a span link to the earlier one.

**The parent is not the span parent.** It comes from a context variable holding
the currently executing agent. Span parentage records whichever span happens to
enclose this one — an HTTP server span, a retry wrapper, a database call — while
the context variable records the enclosing *agent*. That is the edge a topology
needs, and it survives unrelated spans in between. A contextvar rather than a
thread local because agent work is async: it follows an `await` into a task
without leaking across concurrent siblings.

A tool span deliberately does **not** become the current agent. A tool is a
leaf; treating it as an agent would make every subsequent call appear to descend
from it.

The framework wires this at four points, so most code inherits attribution for
free rather than calling the helpers itself:

- the orchestrator's flow-handler dispatch, covering every registered intent
  handler including the streaming path;
- swarm sub-agent execution, which is where real agent-to-agent edges appear;
- steps in `CheckpointManager.run_step`, giving agent-to-tool edges for the tool calls;
- `publish_run_event`, so an `AgentEvent`'s `agent_id` finally names the agent
  that produced the step instead of always reading `system`.

Recording is best-effort throughout. A tracer that cannot start yields `None`
and the work proceeds, because a failure to record telemetry must never fail the
work being recorded. Errors raised by the body propagate untouched; the span is
marked failed on the way past.

`baselith.plugin` doubles as the primary key any per-plugin span attribution
should read, so setting it here means a reader does not have to infer ownership
from a route prefix.

### Log ↔ trace correlation

Every log line written inside a span carries the span's ids, under the field
names the OpenTelemetry convention gives trace context in non-OTLP log formats,
and the request id when the request context is bound:

| Field | Value |
| --- | --- |
| `trace_id` | 32 lowercase hex digits, as on the W3C `traceparent` wire |
| `span_id` | 16 lowercase hex digits |
| `trace_flags` | `01` when the trace was sampled, `00` when it was not |
| `request_id` | The request's `X-Request-ID` |
| `run_id` | The run being executed, when there is one; the same value as `baselith.run.id` on its spans |
| `tenant_id`, `job_id` | On every line of a [background job](task-queue.md#what-a-job-logs) |

`trace_flags` tells a reader whether there is a waterfall to open: a line from
an unsampled request still groups by its `trace_id`, but no backend kept the
trace. No span, or no OpenTelemetry SDK, means no trace fields.

```json
{"event": "retrieving documents", "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736", "span_id": "00f067aa0ba902b7", "trace_flags": "01", "request_id": "c0ffee42", "level": "info"}
```

Two paths fill these fields, because the two kinds of record are rendered in
different places:

- **structlog events.** `merge_contextvars` and the `add_otel_context`
  processor run on the calling thread, inside the request.
- **Foreign records** — uvicorn's access line, `httpx`, any third-party
  library — reach structlog only in the formatter's pre-chain, which runs on
  the `QueueListener` thread, where there is no current span and no request
  context. `configure_logging()` therefore installs a `LogRecord` factory
  (`install_correlation_record_factory`) that stamps every record where it is
  created with the active trace context, under the attribute names of the
  OpenTelemetry logging instrumentation (`otelTraceID`, `otelSpanID`,
  `otelTraceSampled`), and with a snapshot of the structlog context variables.
  The `add_record_correlation` pre-chain processor copies them into the line;
  a value already in the event dict wins. Before, those lines had no
  `trace_id`, `span_id` or `request_id`, so the access line of a slow request
  could not be joined to it.

A handler of your own reads both kinds of record with `record_correlation`,
whatever thread it runs on. `current_trace_context()` returns
`(trace_id, span_id, sampled)` for the active span, or `None`. Both are
exported from `baselith.core.observability.logging`.

```python
import logging

from baselith.core.observability.logging import record_correlation


class RecentLines(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[dict[str, object]] = []

    def emit(self, record: logging.LogRecord) -> None:
        # Whichever of trace_id / span_id / trace_flags / request_id it carries.
        self.lines.append({"logger": record.name, **record_correlation(record)})
```

The join also works from the request side: `RequestIdMiddleware` records the
request id as the `baselith.request_id` attribute of the server span and
answers a traced request with a `traceresponse` header, and an error document
carries a `trace_id` member — see
[RequestIdMiddleware](middleware.md#requestidmiddleware).

### SpanStatus

| Status  | When                  |
| ------- | --------------------- |
| `OK`    | Successful completion |
| `ERROR` | Exception raised      |
| `UNSET` | Not yet completed     |

---

## Telemetry Collector

Thread-safe event counters with optional **Prometheus** export.

```python
from baselith.core.observability.telemetry import TelemetryCollector

telemetry = TelemetryCollector()

# Increment counters (value is keyword-only)
telemetry.increment("chat_request")
telemetry.increment("tokens_used", value=1024)
telemetry.increment("cache_hit")

# Snapshot for dashboards / health endpoints
stats = telemetry.snapshot()
# {
#   "created_at": "2026-02-21T09:00:00",   # ISO timestamp of collector start
#   "counters": {                          # raw count values
#     "chat_request": 142,
#     "tokens_used": 98432,
#     "cache_hit": 97,
#   },
#   "last_updated": {                      # ISO timestamp of last increment per counter
#     "chat_request": "2026-02-21T10:15:03",
#     ...
#   },
# }
```

When `prometheus-client` is installed, all counters are automatically exported to `/metrics`.

---

## Prometheus Metrics

Pre-defined metrics exposed at `/metrics` (Prometheus scrape endpoint). The
framework's own metrics use the `mas_` prefix; the LLM call metrics follow the
OTel Gen AI semantic conventions (`gen_ai_client_*`). All are defined in
`baselith/core/observability/metrics.py`:

| Metric                            | Type      | Description                       |
| --------------------------------- | --------- | -------------------------------- |
| `mas_chat_requests_total`         | Counter   | Chat requests received           |
| `mas_chat_request_latency_seconds`| Histogram | Chat request latency             |
| `mas_chat_request_errors_total`   | Counter   | Chats that failed or were refused, by `route` and `reason`. They answer HTTP 200, so no HTTP metric counts them. `provider_unavailable`: the model, or another service the answer needed, did not answer. `run_failed`: anything else that broke. `budget_exceeded`: a cap was reached. `input_blocked`, `invalid_request`, `conflict`: the request was refused. The [chat alert](../advanced/observability.md#chats-that-fail) counts the first two |
| `gen_ai_client_operation_duration_seconds` | Histogram | Duration of an LLM (or embedding) call that returned, by `gen_ai_provider_name`, `gen_ai_request_model`, `gen_ai_operation_name`; its `_count` is the number of successful calls (a cache hit records nothing) |
| `gen_ai_client_token_usage`       | Histogram | Tokens per call, by `gen_ai_token_type` (`input`, `output`, `cache_read`, `cache_write`) |
| `gen_ai_client_cost_usd_total`    | Counter   | Estimated USD cost per provider, model and tenant |
| `mas_llm_errors_total`            | Counter   | LLM, vision and image calls that ended in an exception after any fallback chain, by `model` (the same label as `gen_ai_request_model`) and `error_type` (the exception class; budget and quota refusals appear under their own names) |
| `mas_llm_fallback_served_total`   | Counter   | Calls answered by a fallback stage |
| `mas_indexed_documents_current`   | Gauge     | Documents currently indexed      |
| `mas_memory_writes_dropped_total` | Counter   | Post-response memory writes dropped because the background backlog (1024) was full |
| `mas_usage_sink_failures_total`   | Counter   | Billed-turn reports a registered usage sink failed to accept, labelled `sink` (a lost ledger write) |
| `mas_privacy_retention_sweeps_total` | Counter | Retention sweeps by `outcome`: `ok`, `failed` (a provider raised, expired data may remain) or `error` (the sweep itself raised); alert on anything but `ok` |
| `mas_recovery_resume_exhausted_total` | Counter | Runs crash recovery closed as failed because they were resumed as often as allowed without completing a step; each one probably took a process down every time, so alert on any increase |
| `baselith_telemetry_spans_dropped_total` | Counter | Spans recorded and never delivered to the OTLP collector, by `reason`. `queue_full`: they end faster than they are sent (`OTEL_BSP_MAX_QUEUE_SIZE`). `export_failed`: the collector refused the batch, or did not answer within the retries. `flush_timeout`: a job's process left before they did |

This is a representative subset — see `metrics.py` for the full set
(indexing runs, feedback, guardrails, online evaluation, HTTP RED, etc.).

`mas_llm_errors_total` is counted by the tracer, not by the call paths: every
LLM call runs inside a `chat <model>` span carrying `gen_ai.operation.name`,
and when an exception leaves such a span `_llm_error_metric.py` increments the
counter once (a nested LLM span leaves it to the outer one, and an embedding
or tool span is not an LLM call). The LLM error ratio is therefore
`mas_llm_errors_total / (mas_llm_errors_total + gen_ai_client_operation_duration_seconds_count{gen_ai_operation_name!="embeddings"})`,
which is what the Helm chart's `BaselithcoreLlmErrorRatio` alert evaluates.
`BaselithcoreLlmServedByFallback` divides `mas_llm_fallback_served_total` by
the same `_count`.

One function, `metric_model_label` in `genai_semconv.py`, names the model for
`mas_llm_errors_total` and for the `gen_ai_*` metrics, so the two join on it. A
self-hosted model carries its provider (`ollama/llama3.2`, `vllm/qwen3-8b`), a
hosted one is its plain id:

```promql
sum by (model) (rate(mas_llm_errors_total[5m]))
/
sum by (model) (
  label_replace(
    rate(gen_ai_client_operation_duration_seconds_count{gen_ai_operation_name!="embeddings"}[5m]),
    "model", "$1", "gen_ai_request_model", "(.*)"
  )
)
```

### Deprecated metrics (registered, never emitted)

Fourteen metrics were registered for several releases without any code
incrementing them: `mas_rerank_requests_total`, `mas_rerank_latency_seconds`,
`mas_rerank_cache_hit_total`, `mas_rerank_cache_miss_total`,
`mas_retrieval_latency_seconds`, `mas_llm_requests_total`,
`mas_llm_tokens_total`, `mas_llm_latency_seconds`, `mas_plugin_load_total`,
`mas_plugin_call_latency_seconds`, `mas_agent_steps_total`,
`mas_agent_tool_calls_total`, `mas_auth_requests_total` and
`mas_auth_token_validation_seconds`. The label-less ones showed up on every
scrape as a permanent `0`. Since 1.10 they are no longer registered at import
and are deprecated for removal in 2.0: reading the constant
(`metrics.LLM_REQUESTS_TOTAL`, …) still works, warns with a
`DeprecationWarning` and registers the collector on first access. Use
`GEN_AI_OPERATION_DURATION` (its `_count`) instead of `LLM_REQUESTS_TOTAL` and
`LLM_LATENCY_SECONDS`, and `GEN_AI_TOKEN_USAGE` instead of `LLM_TOKENS_TOTAL`.
The others have no replacement metric; rerank and retrieval volume is counted
by `baselith_events_total{name="rerank.requests"}` and
`{name="retrieval.requests"}`.

### Multiprocess mode

With several uvicorn workers (`PROMETHEUS_MULTIPROC_DIR` set) every process
writes its metrics to mmap files in that directory and `/metrics` aggregates
them. `metrics.py` creates the directory before the first metric exists, and
`_multiproc.py` keeps it tidy: `clear_stale_multiprocess_files()` removes the
previous run's files (main process only, never the caller's own, and only files
named the way `prometheus_client` names them, such as `counter_12.db` or
`gauge_livesum_12.db`: any other file in the directory, `.db` or not, is left alone),
`reap_dead_worker_gauges()` drops the `live*` gauge files of workers that no
longer run (called by the lifespan of each starting worker), and counters and
histograms of dead workers are deliberately kept. `http_requests_in_progress`
uses `multiprocess_mode="livesum"`. The [runtime state gauges](#runtime-state-gauges)
are not part of this mode.

A queue worker uses the same files for a different reason: every job counts in a process
of its own. There the files of finished processes would pile up, so after each job
`_multiproc_compact.py` folds them into one set, under a lock that readers share, and a
scrape never sees a count twice or not at all. The worker serves the result itself; see
[Task Queue › What the jobs count](task-queue.md#what-the-jobs-count-the-workers-own-metrics).
Operator-facing detail:
[Observability › Metrics](../advanced/observability.md).

### Guardrail metrics

Emitted from the orchestrator guard pipeline
(`baselith/core/orchestration/guard_pipeline.py`) and the tool rate limiter
(`baselith/core/orchestration/rate_limit.py`):

| Metric | Type | Labels | Description |
| ------ | ---- | ------ | ----------- |
| `mas_guardrail_blocks_total` | Counter | `layer`, `reason` | Requests/responses blocked by a guardrail layer |
| `mas_guardrail_redactions_total` | Counter | `layer` | Redactions applied to outbound responses, by layer |
| `mas_guardrail_latency_seconds` | Histogram | `layer` | Wall-clock cost of each guardrail layer per invocation |
| `mas_tool_rate_limited_total` | Counter | `tool_name` | Tool invocations refused by the sliding-window rate limiter |

Emitted for every tool call that goes through the orchestration controls
(`baselith/core/observability/tool_metrics.py`):

| Metric | Type | Labels | Description |
| ------ | ---- | ------ | ----------- |
| `mas_tool_calls_total` | Counter | `tool`, `category`, `outcome` | Tool calls by how they ended: `success`, `failure`, `refused`, `unknown` |
| `mas_tool_call_duration_seconds` | Histogram | `tool` | How long the calls that were made took |

`tool` (and `tool_name` above) holds the first 100 tool names a process sees, then `other`:
MCP servers and plugins bring as many names as they like. A name the model made up is
`unknown`. Which run made a call is in the [run report](orchestration.md#explaining-a-run),
not in a label.

`layer` is one of `input_regex` / `input_moderation` / `output_pii` /
`output_moderation`. `reason` values are low-cardinality category slugs
(pattern-family prefixes, moderation category), never raw content. See
[Guardrails](guardrails.md#prometheus-metrics) and
[Orchestration › Tool burst rate limit](orchestration.md#tool-burst-rate-limit-rate_limitpy).

### Online evaluation metrics

Emitted from `baselith/core/evaluation/service.py` on the sampled production
flows (see [Evaluation › Online evaluation](evaluation.md#online-evaluation)).
`intent` is capped at `EVAL_ONLINE_MAX_INTENTS` distinct values (default 50;
later intents report as `other`), `source` is `checks` (deterministic, no LLM)
or `judge`:

| Metric | Type | Labels | Description |
| ------ | ---- | ------ | ----------- |
| `mas_eval_online_samples_total` | Counter | `intent` | Flows sampled and queued for online evaluation |
| `mas_eval_online_score` | Histogram | `intent`, `source` | Score (0-1) of each evaluated sample |
| `mas_eval_online_quality_total` | Counter | `intent`, `source`, `quality` | Verdicts by quality level |
| `mas_eval_online_flags_total` | Counter | `intent`, `flag` | Failed deterministic checks (`empty`, `too_short`, `refusal`, `guard_blocked`, `ungrounded`) |
| `mas_eval_online_failures_total` | Counter | `stage` | Steps that raised (`checks`, `judge`, `store`, `retention`, `monitor`, `pipeline`, `fleet` — the shared Redis windows, `webhook` — a degradation webhook emission) |
| `mas_eval_online_dropped_total` | Counter | `reason` | Sampled flows dropped because the queue was full (`queue_full`) |
| `mas_eval_online_degraded` | Gauge | `intent`, `source` | `1` while the rolling quality monitor holds the series degraded |

The gauge uses `multiprocess_mode="livemax"`. With the fleet monitor
(`CACHE_BACKEND=redis`, `EVAL_ONLINE_FLEET`) every worker mirrors the shared
fleet state on each tick, so all workers report the same value; without it each
worker monitors its own share of the traffic and a series reads degraded while
any live worker sees it degraded. Either way `max by (intent, source)` is the
right aggregation, and it is what the shipped `AnswerQualityDegraded` alerts use
(see [Observability › Alerting on answer quality](../advanced/observability.md#alerting-on-answer-quality)).
A sustained non-zero `rate(mas_eval_online_failures_total{stage="fleet"}[10m])`
means the fleet monitor cannot reach Redis and is announcing nothing. A sustained non-zero `rate(mas_eval_online_dropped_total[5m])` means
`EVAL_ONLINE_QUEUE_SIZE`/`EVAL_ONLINE_WORKERS` are too small for the sample
rate (or the judge is slow).

### Runtime state gauges

State that other subsystems already keep, exported by one custom collector that
reads it **when Prometheus scrapes**: no timer, no background task, no value
kept between scrapes, nothing running when nobody asks. The collector
(`_RuntimeStatsCollector` in `metrics.py`) is registered at import and declares
no fixed names, so registering it reads nothing; the code it calls
(`_runtime_stats.py`) is imported on the first scrape and is not on the startup
path.

A scrape is passive. Each source is looked up in the modules the process has
already imported and skipped when absent, so a scrape never imports psycopg,
opens a pool or touches the network; a source that fails costs its own series
for that scrape and nothing else. Every label is a fixed or operator-chosen
name, never a tenant, user or run id.

| Series | Labels | Meaning |
| ------ | ------ | ------- |
| `baselith_db_pool_size` | `pool` | Connections the database pool holds, idle or lent out |
| `baselith_db_pool_in_use` | `pool` | Connections not idle: lent out, or being opened |
| `baselith_db_pool_waiting` | `pool` | Requests queued for a connection right now |
| `baselith_db_pool_max_size` | `pool` | Configured ceiling (`DB_POOL_MAX_SIZE`) |
| `baselith_circuit_breaker_state` | `breaker` | `0` closed, `1` half-open, `2` open |
| `baselith_event_bridge_queued` | `bridge` | Events in a routed bridge's outbound queue, not yet appended |
| `baselith_event_bridge_oldest_queued_age_seconds` | `bridge` | Seconds the head of that queue has waited; `0` when empty |
| `baselith_event_bridge_healthy` | `bridge` | `1` while the bridge runs without append or consume failures |

`pool` is `primary`, `primary_async`, `replica` or `replica_async` and only
pools that were built appear; `breaker` is a `get_circuit_breaker` name;
`bridge` is the name a routed bridge was registered under. A process with no
pool, breaker or bridge exports no series for it. Detail per subsystem:
[Database](db.md#pool-observability),
[Resilience](resilience.md#metrics-and-monitoring),
[Events](events.md).

The webhook outbox backlog is a plain gauge rather than a scrape-time read,
because it takes a `COUNT` on the database: the relay publishes
`baselith_webhook_outbox_rows{state}` (see
[Webhooks](webhooks.md#transactional-outbox-webhook_outbox_enabled)), and it
is served under `PROMETHEUS_MULTIPROC_DIR` too.

!!! warning "Not served under `PROMETHEUS_MULTIPROC_DIR`"
    With several workers `/metrics` serves a registry rebuilt from the workers'
    files, which has no place for a collector that reads live in-process state
    (the `process_*` series are absent there for the same reason). A scrape
    that landed on one worker would report that worker's pool alone, and the
    value would change with whichever worker answered, so the series are left
    out rather than served misleadingly.

### Run-events bridge metrics

Set by the [Redis bridge of the run events](orchestration.md#cross-replica-delivery-the-redis-bridge)
as it works, so they are exported in multiprocess mode too. A process without the
bridge has no labelled series.

| Metric | Labels | Meaning |
| --- | --- | --- |
| `baselith_run_events_bridge_outbox_events` | — | Events waiting to be sent to Redis, at most 2048 per process (summed over the live workers) |
| `baselith_run_events_bridge_dropped_total` | `reason` | Events the bridge did not carry. `outbox_full`: progress dropped because Redis was too slow. `outcome_displaced`: an outcome delivered in this process only. `shutdown`: still waiting when the process stopped. `malformed`: received and refused |
| `baselith_run_events_bridge_connected` | `direction` | `publish`: `1` while Redis answers, checked every five seconds and at each send. `listen`: `1` while the subscription is open. Over several workers, `0` if any live one is at `0` |

A Redis that is stalled but keeps its connections open turns `publish` to `0` and
leaves `listen` at `1`: alert on `publish`, or on a rise of
`dropped_total{reason="outbox_full"}`.

### Update-notice metric

`baselith_update_available{component,security}` (Gauge, `UPDATE_AVAILABLE`) is
written by `baselith/core/plugin_updates` on every check: `1` while an update is
available, `0` otherwise. `component` is `core` or `plugin:<name>`; `security`
is `"true"` only for a framework update a published advisory affects. The gauge
uses `multiprocess_mode="mostrecent"` and series are never removed, so a
recycled worker's fresh `0` supersedes a dead worker's stale `1`. See
[Plugin Updates › Metric and alerts](plugin-updates.md#metric-and-alerts).

Three more series describe one-click update runs. The API workers sweep the
run store into them once a minute on a host with `UPDATE_APPLY_ENABLED` (the
updater process itself is not scraped):
`baselith_update_run_total{subject,outcome}` (Counter, `UPDATE_RUN_TOTAL`;
each finished run counted once across workers and restarts),
`baselith_update_run_inflight_age_seconds{subject}` (Gauge,
`UPDATE_RUN_INFLIGHT_AGE`; seconds since the subject's executing run last
changed state, `0` when none) and `baselith_update_rollback_failed_runs{subject}`
(Gauge, `UPDATE_ROLLBACK_FAILED`). `subject` is `core` or `plugin:<name>`;
`outcome` is the terminal state. Both gauges use `mostrecent`.

---

## Audit Log

Immutable, append-only log for security-relevant events. An event raised without a
user id is attributed to the request's bound user, and, where no request bound one (a
queued job, a resumed run), to the [agent principal](auth.md#the-agent-principal) the
work runs under; with nothing bound it stays unattributed rather than misattributed.

`AuditLogger` writes typed `AuditEventType` events to one or more sinks. The
`log` method is async and keyword-only past the event type:

```python
from baselith.core.observability.audit import AuditLogger, AuditEventType

audit = AuditLogger()  # or use get_audit_logger() for the shared instance

await audit.log(
    AuditEventType.AUTH_LOGIN,
    user_id="user-123",
    resource="auth",
    action="login",
    success=True,
    ip_address="1.2.3.4",
    details={"method": "jwt"},
)
```

Convenience helpers `log_auth`, `log_api_request`, and `log_chat` wrap the
common event types.

The durable SQLite sink commits events in groups: `log` still returns only after
the event's batch has committed, so an acknowledged event is durable, but events
that arrive together share one transaction and one `fsync`
(`AUDIT_BATCH_SIZE`, `AUDIT_BATCH_LINGER_MS`, `AUDIT_QUEUE_SIZE`, with back-pressure
when the queue is full); see [Group commit](audit-trail.md#group-commit).

Each group commit brings the truncation checkpoint up to the chain
(`reconcile` in `baselith/core/observability/audit_checkpoint.py`), which starts by
reading the chain's bounds. They are read with two scalar subqueries,
`(SELECT MIN(seq) FROM audit_log)` and `(SELECT MAX(seq) FROM audit_log)`, each
an index seek. A single `SELECT MIN(seq), MAX(seq)` returns the same two numbers,
but SQLite answers it by scanning the table: measured on 300,000 rows in an
in-memory SQLite, the read went from 5.5 ms to 0.005 ms per group commit.

The tool path has four members of `AuditEventType`. `TOOL_INVOKE`
(`tool.invoke`) and `TOOL_BLOCKED` (`tool.blocked`) record a tool call, one per
call, when it ends: `details` carry `outcome`, `duration_ms` and `run_id`.
`TOOL_START` (`tool.start`) is written before a call that can have an effect, and
shares its `details.call_id` (see
[Audit Trail](audit-trail.md#tool-invocations-toolinvoke-toolblocked)).
`TOOL_HOOK_GRANT` (`tool.hook_grant`) is written by the tool-hook registry the
first time it resolves whether a plugin's hooks may read argument and result
views, and each time that answer changes: `resource` is the plugin, `action`
is `tool_hooks.args`, `success` says whether the views are granted and
`details.reason` names the condition that decided. It is a **system event**:
the request during which the grant happened to be resolved did not decide
it, so the registry builds the `AuditEvent` itself with `user_id="system"`
and no tenant and hands it to `AuditLogger.log_event`, which does not fill
in the request-bound identity the way `log` does. A run has two:
`RUN_CANCEL` (`run.cancel`) and `RUN_MESSAGE` (`run.message`), one per request to
stop it or to [tell it something](orchestration.md#a-message-from-the-user), refused
ones included; the message's id and length are recorded, its text is not.
`RUN_STOP` (`run.stop`) records each change to
[what must not run](orchestration.md#stopping-everything-a-tenant-or-an-agent). The full list of events
and their sources is in
[Audit Trail › What gets recorded](audit-trail.md#what-gets-recorded).

Changes the system makes to its own behavior (a learned routing override, a
prompt label moving to another version) are recorded through
`baselith.core.observability.self_modify.audit_self_modification`, which gives
every `self_modify.*` event the same `details`: `before`, `after`, `reason` and
`actor`. It is fire-and-forget and never raises, so recording a decision cannot
change it. See
[Audit Trail › Self-modification](audit-trail.md#self-modification-self_modify).

`user_id` and `tenant_id` are optional, in `log` and in `audit_emit()` alike.
Left out, each defaults to the identity bound to the request context
(`baselith.core.context`), so a call site several layers below the route still
records who acted and for which tenant. Outside a request both stay `None`: an
unbound tenant is never written as `default`. A value passed explicitly always
wins.

From synchronous code `audit_emit()` schedules the write as a task on the
running loop. Those tasks are flushed at shutdown:
`await flush_pending_audit_events(timeout=3.0)` waits for the ones still in
flight, cancels whatever is left after the timeout and returns that count. The
API lifespan runs it as the critical `audit_events` teardown step, before the
database pools close. A component that holds audit rows back (the auth
middleware's per-window summary of suppressed rejections) registers a callable
with `register_drain_hook()`; the flush runs those first, so what they hold is
emitted rather than lost with the process.

The hash-chained SQLite sink behind it is safe to share between processes:
every uvicorn or task-queue worker opens its own sink on the same file, and each
append reads the chain head and inserts the new row inside one
`BEGIN IMMEDIATE` transaction, so concurrent workers never link two rows to the
same predecessor. Chain layout, keyed hashing and verification are covered in
[Audit Trail](audit-trail.md). To export the trail (a SIEM collector), read it with the
sequence cursor, `AuditQuery(after_seq=..., ascending=True)`, described there under
[Shipping the trail out](audit-trail.md#shipping-the-trail-out-a-cursor-for-exporters).

Three properties of that sink matter to a caller:

- **The stored record is the hashed one.** A record is brought to the shape a
  read gives back before it is hashed (`audit_digest.storable_payload`): a
  non-string id becomes text, `success` a bool, `details` plain JSON types. A
  value the JSON and SQLite round trip changes (an integer key in `details`,
  for instance) therefore verifies, instead of reading as tampering.
- **`verify_chain()` does not hold up writers.** It reads through a read-only
  connection of its own and streams the rows, so appends continue while it runs
  and the trail is never loaded into memory. It still re-hashes every record:
  from async code call it with `await asyncio.to_thread(sink.verify_chain)`.
- **A query is one page.** `AuditQuery.limit` is held to `0..10000`
  (`MAX_QUERY_LIMIT`) and `offset` to zero or more; a negative limit does not
  mean "no limit". Read further with the `after_seq` cursor.

---

## Health Checks

`CachedHealthCheck` wraps a user-supplied async check function and caches the
result for `cache_ttl` seconds (default `30`). Use `get_health_checker()` to
obtain the shared instance:

```python
from baselith.core.observability.health import get_health_checker

checker = get_health_checker(cache_ttl=30)

# check_fn returns Dict[str, bool] of per-service health
async def check_fn():
    return {"redis": True, "qdrant": True, "postgres": False}

status = await checker.get_status(check_fn)
# HealthStatus(status="degraded", services={...}, latency_ms=..., cached=False)

checker.invalidate()  # force a fresh check on the next get_status()
```

`HealthStatus` carries `status` (`"healthy"` / `"degraded"` / `"unhealthy"`),
`services` (`Dict[str, bool]`), `latency_ms`, and `cached`. The `/health` and
`/health/ready` endpoints use this aggregator.

---

## Configuration

```bash
# Logging
LOG_LEVEL_CONSOLE=INFO          # Console log level: DEBUG, INFO, WARNING, ERROR
LOG_LEVEL_FILE=INFO             # File log level
LOG_JSON=true                   # Emit JSON (production) or human-readable (dev)
LOG_MASKING_ENABLED=true        # Redact PII/credentials from log messages
BASELITH_LOG_DIR=logs           # File-sink directory (plain env var); pin an
                                # absolute path so the sink does not depend on
                                # the working directory. app.log there holds
                                # one JSON object per line

# OpenTelemetry
TELEMETRY_ENABLED=false         # Master switch for OTel traces/metrics/logs
TELEMETRY_OTEL_ENDPOINT=http://localhost:4317   # OTLP collector (:4318 for HTTP)
TELEMETRY_OTEL_PROTOCOL=grpc                     # grpc | http/protobuf
TELEMETRY_TRACES_SAMPLE_RATE=                    # ParentBased(TraceIdRatio), 0.0–1.0; unset = 1.0 (dev) / 0.1 (production)
TELEMETRY_METRICS_ENABLED=false                  # Push OTel-native metrics via OTLP
TELEMETRY_LOGS_ENABLED=false                     # Push log records via OTLP
TELEMETRY_CONSOLE_EXPORT=false                   # Also export spans/metrics/logs to stdout
DEPLOYMENT_ENVIRONMENT=development               # deployment.environment resource attr
SERVICE_VERSION=                                 # service.version (defaults to package version)

# OpenInference enrichment (both off by default; plain env vars, not
# pydantic-settings — see "OpenInference enrichment" above)
BASELITH_OPENINFERENCE_ENABLED=false             # OpenInference attrs on LLM spans
BASELITH_OPENINFERENCE_CAPTURE_CONTENT=false     # + prompt/completion text (PII!)

# ASGI receive/send sub-spans under every request (plain env var, off by
# default; see "The OTel backbone" above)
BASELITH_OTEL_ASGI_SUB_SPANS=false
```

!!! info "Telemetry is opt-in; Prometheus is always on"
    OTel traces/metrics activate only when `TELEMETRY_ENABLED=true` *and* the
    `opentelemetry` SDK is installed; otherwise the `Tracer` API stays an
    in-process no-op exporter. The Prometheus `/metrics` scrape endpoint is
    independent and available whenever `prometheus_client` is installed. All
    paths degrade gracefully — a missing optional package never raises.

!!! tip "Advanced Configuration"
    For fine-grained control over the logging engine and Uvicorn handlers via YAML, see [Advanced Observability](../advanced/observability.md#custom-configuration-via-yaml).

!!! tip "Zero-Dependency Fallback"
    If `structlog`, `prometheus_client`, or `opentelemetry` are not installed, all observability features degrade gracefully to stdlib equivalents. No exceptions are raised.

## Log masking

The structlog processor `redact_sensitive` runs on every log entry, on the
structlog chain and the foreign-log pre-chain alike, while `LOG_MASKING_ENABLED`
is on. A config that cannot be read keeps it on. It works in two passes. The
first goes by key: a field whose name marks it a secret (`token`,
`authorization`, `password`, `pwd`, `private_key`, …) is replaced whole,
recursively through nested dicts, lists and tuples. The second goes by value:
every remaining string has its emails masked to the first three characters of
the local part, and the credentials inside it redacted:

The value pass runs on the calling thread for every string of every entry, and
almost none of them hold a secret, so each regex is skipped when it cannot
match: the email pass needs an `@`, the credential and bearer passes need one
of the vocabulary keywords, the token pass needs one of its three prefixes
(`eyJ`, `ya29.`, `1//`). Every test is a necessary condition of the regex it
guards, so the output is identical to running all of them — about 1 µs instead
of 17 µs on an ordinary line, 20 µs instead of 320 µs on a traceback. The
keyword test is a lowercase substring match, which equals the regexes'
case-insensitive match only for ASCII text (`re.IGNORECASE` also folds `ſ`, `ı`
and the Kelvin sign onto ASCII letters), so a string with any non-ASCII
character always takes every pass. The keyword and prefix tests are a plain loop
over the needles rather than `any()` over a generator expression: the result is
the same, and a record that holds no secret spends less on the test itself.

| Form in the message | Logged as |
|---|---|
| `password=hunter2`, `token: abc` | `password=[REDACTED]`, `token: [REDACTED]` |
| `{"password": "x"}`, `'api_key': 'k'` (JSON, Python repr) | `{"password": "[REDACTED]"}`, `'api_key': '[REDACTED]'` — quotes kept |
| `Authorization: Bearer <token>` | `Authorization: [REDACTED]` — the scheme word belongs to the value |
| `password hunter2`, `Bearer abcdefgh123` | `password [REDACTED]`, `Bearer [REDACTED]` |
| a JWT (`eyJ….….…`) anywhere | `[REDACTED]` |
| `redis://user:pw@host` inside a text | `redis://[REDACTED]@host` |

**Nothing to hide, nothing to mask.** A value that holds nothing is left as it is, by
key and in text: a secret-named field whose value is `None` or `""`, and an unquoted
`null` / `None` or an empty quoted value after a credential key (`"session_id": null`).
Masking them turned a valid JSON document into an invalid one and hid that there was no
session at all. A quoted `"null"` is a string and is still masked. The key verdict
(`_key_is_sensitive`) is a pure function of the field name, so it is computed with one
compiled alternation and remembered for the 1024 most recent names of up to 128
characters; a longer name is judged each time and never stored.

The audit trail's logger sink passes the event to this pipeline as **fields** (message
`audit_event`), not as a pre-rendered JSON document, so the value pass no longer reads
a 300-character document as free text on every audit line.

**One vocabulary.** The key pass, the message pass, the Sentry scrubber and
`redact_secrets` below all read the same keyword list
(`_CREDENTIAL_KEYWORDS` in `baselith/core/observability/redaction.py`): password,
`passwd`, `pwd`, secret and `secret_key`, token, `api_key`, `private_key`,
`access_key`, authorization, bearer, credential(s), session, `jwt`, assertion,
verifier — with their `-`/`_`/camelCase spellings. A name added there is masked
everywhere at once. They differ only in how a key is read:

- **Structured keys** match when the keyword appears *anywhere* in the name, so
  `max_tokens` is masked too. A key is a declared field: over-masking it costs
  one readable value, missing it leaks the secret.
- **Keys inside text** match when one of the key's words *ends* in a keyword;
  a word ends at `_`, `-`, the end of the key or a camelCase hump —
  `access_token`, `clientSecret`, `x-api-key`, `db_pwd`, `token_type` and
  `passwordHash` qualify; `tokenizer=cl100k`, `max_tokens=4096` and
  `secretary: Jane` do not.
  A value after `:` or `=` is always masked. A value after a bare space is
  masked only when it carries an auth scheme or looks like a credential (a
  digit or a symbol), so `password hunter2` is masked and
  `the password policy requires…` stays readable.

A quoted value with no closing quote (a truncated message) is masked to the end
of the line. Every pattern is linear on hostile input: the key lookahead is
confined to one word, quoted values consume one character or one escape at a
time, and the email pattern is anchored to the start of its character run —
anchored to `\b` it restarted at every dot of `a.a.a.…`, and `"a." * 50000`
cost seconds per log entry. `tests/unit/core/observability/test_redaction_vocabulary.py`
pins the linearity.

The stdlib `SensitiveDataFilter` (`baselith.core.observability.setup`) applies the same
masking to the handlers it guards. It leaves a structlog record alone: that
record's message is the event dict, already redacted by `redact_sensitive`.
Stringifying it made the formatter fail on every structlog line on the
`ensure_logging_configured()` path (the MCP server's), which printed
`--- Logging error ---` and lost the line. `redact_url_credentials(url)` drops the
userinfo from a connection string, including a username-only token
(`https://<token>@host`). When the URL cannot be parsed it still strips
everything up to the authority's last `@`, for scheme-relative URLs
(`//user:pw@host`) as well. Anything that is not a `str` comes back as
`[REDACTED]`.

Text that arrives from outside the process is escaped before it is logged by
`sanitize_log_value` (`baselith/core/utils/logsafe.py`, see
[Security › Log Injection](../advanced/security.md#log-injection-untrusted-values-in-log-lines)).
A value whose characters are all printable once the newline family is escaped,
which is nearly every value, is returned as it is; only a value that holds a
non-printable character is rebuilt character by character.

## URL masking

A URL can carry a credential in four places: the userinfo (`user:pw@`), the
query (`?token=`), the fragment, and the path itself, which is how hosted
services publish a *capability URL* (`https://host/api/s/<SECRET>/mcp`).
`redact_url_credentials` above handles the first. `mask_url(url)` and
`mask_urls_in_text(text)` in `baselith.core.observability.url_masking` handle
all four, for a URL that is about to be written into a log line, an error
message or an identifier. They are not re-exported from
`baselith.core.observability`.

```python
from baselith.core.observability.url_masking import mask_url, mask_urls_in_text

mask_url("https://user:pw@api.example.com:8443/v1/hooks/EXAMPLEtokenValue123/run?token=abc&page=2#frag")
# 'https://api.example.com:8443/v1/hooks/<h:e8cb833be5436765>/run?token=[REDACTED]&page=2'

mask_urls_in_text('HTTP Request: POST https://api.example.com/s/Zx9qWert7Yu1/mcp "HTTP/1.1 200 OK"')
# 'HTTP Request: POST https://api.example.com/s/<h:722bd9fb30e3cd85>/mcp "HTTP/1.1 200 OK"'
```

| Part of the URL | What `mask_url` does |
| --------------- | -------------------- |
| Scheme, host, port | Kept. |
| Userinfo | Removed, with `redact_url_credentials`. |
| Path | An allowlist, not a list of secret shapes. A `/`-separated segment is kept only when it is empty, a plain word (`^[A-Za-z][A-Za-z_-]{0,14}$`) or a short version or number (`^v?[0-9]{1,3}(\.[0-9]{1,2})?$`). Every other segment becomes `<h:` + the first 16 hex digits of the SHA-256 of the segment as written + `>`. |
| Query | Each `key=value` pair is judged on its own. The value becomes `[REDACTED]` when the key names a credential (the structured-key rule of [Log masking](#log-masking), so `max_tokens` counts) or the value is not plain by the path rule. A key that is not plain is redacted whole. |
| Fragment | Dropped. |
| A URL that cannot be parsed | `[REDACTED]`. |

The path rule is the one the MCP client uses to name a server (see
[MCP › Server identity](mcp.md#server-identity)), and the helpers it needs
(`mask_secret_path`, `segment_looks_secret`, `DIGEST_HEX_CHARS`) are
re-exported from `baselith.core.mcp.server_identity` unchanged. The digest is
stable, so one URL always reads the same in a log and two URLs that differ only
in a secret segment stay distinguishable, and a rule that errs towards hiding
means a harmless segment such as `tenant42` or `2024-11-05` is digested too.

`mask_urls_in_text` runs `mask_url` on every `scheme://...` run of a message.
A message with no `://` is returned as it is, without running the expression.
A URL match stops at whitespace, quotes and angle brackets, so a segment that
is already masked (`<h:...>`) ends it: masking is idempotent, and masking a
masked message changes nothing. An apostrophe is legal in a URL, so it ends the
match only when no more of the URL follows it.

### URLs on spans

The HTTPX instrumentation records the whole URL of each outbound call. Hooks
(`baselith/core/observability/_span_urls.py`) pass `http.url` and `url.full`
through `mask_url` before the span is exported or read in the process, for sync
and async clients and for each hop of a redirect. If you capture headers with
`OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_*`, the URLs in `Location`,
`Referer` and the others are masked too. A span and a log line show the same
masked URL for the same call.

An exception that leaves a framework span is recorded with its message, and an
HTTP client's error quotes the URL (`… for url 'https://…?key=…'`). When a URL in
the message, or in one of its causes, is not plainly safe, the span carries the
message with the URL masked and no stack trace, which would print the original.

The FastAPI server span gets the same treatment: the path and the query of an
incoming request are masked in `http.url`, `http.target`, `url.path` and
`url.query`. `http.route` keeps the template (`/runs/{run_id}`), so group and search
by that, or by `baselith.run.id`, not by the raw path.

What the hooks do not cover: a client instrumentation you install yourself.

### The `httpx` and `httpcore` log filter

`httpx` logs every request at INFO as `HTTP Request: POST <full URL> "HTTP/1.1 200 OK"`,
with the URL passed as a `%s` argument, so a secret in it would reach the log
whatever the structlog processors do to the fields of an entry.
`configure_logging()` mounts a `UrlMaskingFilter`
(`baselith/core/observability/logging/_url_filter.py`) on the loggers `httpx`,
`httpcore` and five `httpcore` children (`httpcore.connection`,
`httpcore.http11`, `httpcore.http2`, `httpcore.proxy`, `httpcore.socks`). A
logger's filter applies only to records created on that very logger, which is
why the children are named one by one. Loggers outside that list are not
filtered.

- **Before any handler.** The filter rewrites the formatted message through
  `mask_urls_in_text`, so every handler receives the masked text.
- **Installed on every path.** `configure_logging()` is what
  `ensure_configured()` (the API factory, the migrations environment) and
  `ensure_logging_configured()` call, and it installs the filter before it
  checks for `structlog`, so the stdlib fallback is covered too.
- **Idempotent.** A logger that already carries the filter is left alone, so
  calling `configure_logging()` again adds no second filter. A record already
  masked is not rewritten.
- **Cheap.** The expression runs only when the formatted message contains
  `://`.
- **Never drops a record, never raises.** A record whose message cannot be
  formatted or masked is kept with the text
  `[log message withheld: its URLs could not be masked]`, not written raw.

The MCP client does not rely on the filter for its own records: it logs
`server=<identity>` and never the URL (see
[MCP › Server identity](mcp.md#server-identity)).

## Redacting third-party text

`baselith.core.observability.redaction.redact_secrets(text, secrets=())` and
`safe_snippet(text, secrets=(), limit=200)` mask credentials in free text that
may echo one back, such as a provider's error body or a transport error. They
apply the message pass above — the same vocabulary, the same `key=value`, JSON,
Python-repr and `key <credential-shaped value>` forms, bearer tokens and JWTs —
plus OAuth `code` values (a numeric `code`, an HTTP status, is kept).
`safe_snippet` redacts before it truncates, collapses control characters to a
single line and bounds the length. `baselith.core.connectors` builds every error message
with them.

`redact_value(value)` is the same module's pass for a **structured** value
that is about to be handed to code the caller does not own. It is the pass the
log pipeline runs on every structured field, as a public function: a `dict`
entry whose key names a credential is replaced with `[REDACTED]`, and every
remaining string has its e-mail local parts and inline credentials masked.
Lists and tuples are walked; a value of any other type is returned as is. The
input is never mutated: a `dict`, `list`, `tuple` or `str` comes back as a
redacted copy.

```python
from baselith.core.observability.redaction import redact_value

redact_value({"to": "john.smith@example.com", "api_key": "sk-live", "n": 3})
# {"to": "joh***@example.com", "api_key": "[REDACTED]", "n": 3}
```

Unlike the log processor it does not consult `LOG_MASKING_ENABLED`: it always
masks.

!!! note "Tool-hook views and approval previews use a stricter pass"
    What a tool hook is shown of a call's arguments and result, and what a
    reviewer is shown on an approval request, is **not** masked with this
    module's log passes. It goes through a dedicated pass in
    `baselith/core/orchestration/hook_redaction.py`, which adds Unicode
    normalisation, URL userinfo, cookie headers, credential-named query
    parameters, credential keys judged by word and prefix-shaped tokens on
    top of `redact_text`. Log masking is unchanged by it: a key such as
    `max_tokens` is still masked in a log field (substring rule) and
    readable in a hook view (word rule). See
    [Orchestration › What a view masks](orchestration.md#what-a-view-masks-and-what-it-does-not).

The patterns run on text an outside party controls, so they are written to stay
linear and complete: the keyword is found by a lookahead confined to one word,
so a key of any length is seen, a non-credential pair never swallows a
credential behind it (`status=token=…`), and nothing backtracks quadratically.
In addition
callers bound the input first — `safe_snippet` cuts at 4096 characters, and
`describe_exception` (`baselith.core.services.llm.exceptions`) does the same before it
redacts an upstream error.
