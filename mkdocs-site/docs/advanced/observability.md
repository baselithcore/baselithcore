---
title: Observability
description: Tracing, metrics, and structured logging
---

<!-- markdownlint-disable-file MD046 -->

<!-- markdownlint-disable MD046 -->
**Observability** is the ability to understand the internal state of a system by analyzing its outputs. In BaselithCore, observability is **fundamental** for debugging, performance tuning, and incident response.

!!! info "The Three Pillars of Observability"
    Modern observability is built on three complementary pillars:

    1. **Logs**: Discrete events with timestamps (the "what happened")
    2. **Metrics**: Numerical measurements aggregated over time (the "how much")
    3. **Traces**: Request paths through distributed services (the "where and how")

---

## Observability Architecture

The framework integrates a complete observability stack:

```mermaid
flowchart LR
    subgraph Application["Application"]
        A1[Backend]
        A2[Workers]
        A3[Plugins]
    end

    subgraph Collectors["Collectors"]
        C1[OpenTelemetry Collector]
        C2[Prometheus Scraper]
    end

    subgraph Storage["Storage & Visualization"]
        S1[(Jaeger - Traces)]
        S2[(Prometheus - Metrics)]
        S3[(Loki - Logs)]
        G[Grafana Dashboards]
    end

    A1 --> C1
    A2 --> C1
    A3 --> C1

    C1 --> S1
    C2 --> S2
    Application --> S3

    S1 --> G
    S2 --> G
    S3 --> G
```

| Component   | Technology             | Function                            |
| ----------- | ---------------------- | ----------------------------------- |
| **Tracing** | OpenTelemetry + Jaeger | Distributed request tracing         |
| **Metrics** | Prometheus + Grafana   | Numerical metrics and dashboards    |
| **Logging** | structlog + Loki       | Structured and searchable JSON logs |

The audit trail is the fourth signal and answers a different question: *who
changed what, and why*. Besides security events it records every change the
system makes to its own behavior — a learned model-routing override, a prompt
label moving to another version, a synthesised skill taking effect — as a
`self_modify.*` event carrying the value before, the value after, the reason
and the actor. The record is written when a decision changes, not per request,
so it stays readable at production volume. See
[Audit Trail](../core-modules/audit-trail.md#self-modification-self_modify).

---

## Distributed Tracing

Tracing allows you to follow a request as it traverses multiple system components. It is essential for understanding latency, bottlenecks, and errors in distributed systems.

### Why Tracing is Important

In BaselithCore, a single request can:

1. Pass through the orchestrator
2. Be forwarded to a specialized agent
3. Call the LLM service
4. Query the vector store
5. Save to cache

**Without tracing**, an error or slowdown requires hours of manual log analysis. **With tracing**, you immediately see where time is being spent.

### Implementation in Code

```python
from baselith.core.observability import get_tracer
from baselith.core.context import get_current_tenant_id

# Create a tracer for your module/plugin
tracer = get_tracer("my-plugin")

async def my_operation(data: dict):
    # Start a span for this operation
    with tracer.start_span("process_data") as span:
        # Add useful attributes for debugging
        span.set_attribute("data_size", len(data))
        span.set_attribute("tenant_id", get_current_tenant_id())

        # Operations automatically traced within the span
        processed = await transform_data(data)

        # Nested spans for internal operations
        with tracer.start_span("llm_call") as llm_span:
            llm_span.set_attribute("model", "gpt-4")
            result = await llm.generate(processed)
            llm_span.set_attribute("tokens_used", result.tokens)

        span.set_attribute("result_count", len(result))
        return result
```

!!! note "Nesting crosses tracers, not just spans"
    `get_tracer(name)` returns one tracer per name, and every subsystem asks for
    its own (`agent`, `llm-service`, `embedding-service`, `prompt-registry`).
    The "current span" a new child attaches to is a **process-wide** context
    variable shared by all of them, so a span opened under *another* tracer's
    span is still its child and stays in the same trace. That is what makes one
    request read as a single waterfall when the OpenTelemetry SDK is not
    installed and the framework's own tracer is doing the work; the variable
    still follows the task, so concurrent requests never merge. A per-tracer
    variable would isolate the lookup by name and turn every span into the root
    of its own single-span trace — flattening the waterfall and, with it, any
    attribution of a model call to the agent that made it.

### How to Read a Trace in Jaeger

When you open the Jaeger UI (`http://localhost:16686`), you will see:

1. **Service Dropdown**: Select the service — BaselithCore registers as `baselith-core` (the `service_name` the lifespan passes to `setup_telemetry()`)
2. **Operation Dropdown**: Filter by specific operation
3. **Timeline View**: Visualize the duration of each span

**Common interpretation:**

- Very long spans = slow operations (likely LLM or DB)
- Gaps between spans = I/O time or waiting
- Red spans = errors

### Configuration

```env
# Enable OpenTelemetry traces/metrics/logs export
TELEMETRY_ENABLED=true

# OpenTelemetry Collector / OTLP endpoint (all three signals)
TELEMETRY_OTEL_ENDPOINT=http://localhost:4317

# OTLP wire protocol: grpc (default, :4317) or http/protobuf (:4318).
# OTEL_EXPORTER_OTLP_PROTOCOL is accepted as an alias.
TELEMETRY_OTEL_PROTOCOL=grpc

# Head sampling ratio — ParentBased(TraceIdRatio), 0.0–1.0.
# Unset: 1.0 outside production, 0.1 when APP_ENV/ENVIRONMENT is production.
# TELEMETRY_TRACES_SAMPLE_RATE=1.0

# Push OTel-native metrics over OTLP: only what the OpenTelemetry
# instrumentors record (HTTP server/client), NOT the Prometheus series
# (see "Metrics over OTLP" below for what carries what)
TELEMETRY_METRICS_ENABLED=false

# Ship log records over OTLP as well as to stdout
TELEMETRY_LOGS_ENABLED=false

# Also export spans/metrics/logs to stdout (pipeline debugging)
TELEMETRY_CONSOLE_EXPORT=false

# Resource attributes attached to every span/metric
DEPLOYMENT_ENVIRONMENT=production   # deployment.environment
SERVICE_VERSION=                    # service.version (defaults to package version)
```

!!! info "Provider setup"
    Provider configuration is centralized in `baselith/core/observability/otel.py`:
    a rich `Resource` (`service.name/version/namespace/instance.id`,
    `deployment.environment`), a `ParentBased(TraceIdRatio)` sampler, OTLP
    span + metric + log export, FastAPI/HTTPX/Redis auto-instrumentation
    (SQL statements with `TELEMETRY_DB_SPANS_ENABLED=true`, see
    [Database › SQL spans](../core-modules/db.md#sql-spans-telemetry_db_spans_enabled)),
    and W3C TraceContext+Baggage propagation — installed
    idempotently on startup and flushed on shutdown. The homegrown `Tracer`
    spans bridge into this provider, so custom spans reach the collector too.
    All three signals share one `Resource`, so a backend can join a log line to
    the span it was written inside.

!!! tip "Pointing at an HTTP collector"
    `TELEMETRY_OTEL_PROTOCOL=http/protobuf` switches every signal to OTLP/HTTP,
    whose default port is **4318**, not 4317. Set the endpoint to the collector
    root (`http://collector:4318`) and leave the path off: the per-signal
    `/v1/traces`, `/v1/metrics` and `/v1/logs` suffix is appended for you.
    This matters because the SDK appends it only for endpoints it reads from
    the environment — an explicit endpoint is used verbatim, so a collector
    root handed straight to the HTTP exporter would 404 on every batch with
    nothing raised anywhere.

!!! tip "Logs as the third signal"
    `TELEMETRY_LOGS_ENABLED=true` installs a `LoggerProvider` and attaches its
    handler to the root logger, **in addition to** stdout logging — never
    instead of it. The structlog chain already stamps `trace_id`/`span_id` on
    every entry (see below); exporting the records hands the backend those
    fields structured, rather than leaving them to be re-parsed out of a
    scraped file. Each record is shaped for the OpenTelemetry log data model:
    the body is the event text, every bound field (`user_id`, `request_id`, …)
    is an attribute, cut at 4096 characters, and a traceback becomes
    `exception.type` / `exception.message` / `exception.stacktrace` — see
    [Log export over OTLP](../core-modules/observability-module.md#log-export-over-otlp-otel_logspy).
    Records emitted by the export path itself (the OTel SDK,
    gRPC, urllib3) are dropped from the OTLP sink only, because exporting them
    turns one failed batch into an unbounded feedback loop.

**Start Jaeger (Development):**

```bash
docker run -d --name jaeger \
  -p 127.0.0.1:16686:16686 \
  -p 127.0.0.1:4317:4317 \
  jaegertracing/all-in-one:1.76.0
```

Access UI: `http://localhost:16686`

!!! warning "Keep the collector off the network"
    The Jaeger UI has no authentication and every span it holds is application
    internals: request URLs, tenant ids, model names, prompt metadata. Bind it
    to loopback (as above) and reach it through an SSH tunnel, or put an
    authenticating proxy in front. The same applies to the
    `observability` profile of `compose.yaml`, where Jaeger, Prometheus and
    Grafana are all published on `127.0.0.1` only. Prometheus there also runs
    **without** `--web.enable-lifecycle`: that flag exposes unauthenticated
    `POST /-/reload` and `/-/quit`, a remote shutdown of the monitoring that is
    supposed to notice the incident. Reload with
    `docker compose kill -s SIGHUP prometheus` instead.

!!! note "Setting telemetry up twice in one process"
    OpenTelemetry forbids replacing the global `TracerProvider`, so the first
    `setup_telemetry()` fixes the provider (its resource and sampler) for the
    life of the process. A later `setup_telemetry()` after `shutdown_telemetry()`
    — a second app lifespan in the same process, as with `TestClient` — swaps
    fresh span exporters in behind that provider instead of silently exporting
    to the one that was shut down. Metric push cannot be re-armed after shutdown:
    the second setup logs a warning and leaves metrics off.

### Metrics over OTLP

Two metric pipelines exist and they are **not** mirrors of each other.

- **`/metrics` (Prometheus, always on).** Every series the framework and the
  plugins define with `prometheus_client`: the `http_*` request series, the
  `mas_*` series (chat, LLM errors, guardrails, ...), the LLM
  `gen_ai_client_token_usage`, `gen_ai_client_operation_duration_seconds` and
  `gen_ai_client_cost_usd_total` series, the evaluation and update counters,
  the runtime gauges (`baselith_db_pool_*`, `baselith_circuit_breaker_state`,
  `baselith_event_bridge_*`) and any plugin metric (see
  [Creating Custom Metrics](#creating-custom-metrics)).
- **OTLP metric push (`TELEMETRY_METRICS_ENABLED=true`).** A `MeterProvider`
  with a periodic OTLP exporter, installed before the instrumentors run. The
  application code itself records **nothing** through the OpenTelemetry metrics
  API, so what leaves is what the installed instrumentors record: the HTTP
  server metrics of the FastAPI instrumentor (with the instrumentation
  releases in the current lock: `http.server.duration`,
  `http.server.active_requests` and `http.server.response.size`; with
  `OTEL_SEMCONV_STABILITY_OPT_IN=http` the stable
  `http.server.request.duration` and `http.server.response.body.size`
  instead, and `http/dup` emits both families) and the HTTP client metrics of
  the HTTPX instrumentor. The exact names are the instrumentation package's,
  not ours. Probe and scrape paths (`/health`, `/health/ready`, `/metrics`) are
  excluded, as they are for spans.

| Series | `/metrics` | OTLP push |
| ------ | :--------: | :-------: |
| `http_requests_total`, `http_request_duration_seconds`, `http_requests_in_progress` | yes | no |
| `gen_ai_client_*` (tokens, duration, cost by tenant) | yes | no |
| `mas_*` (chat, LLM errors, guardrails), evaluation, update and plugin series | yes | no |
| `baselith_db_pool_*`, `baselith_circuit_breaker_state`, `baselith_event_bridge_*` | yes (single-process mode only) | no |
| `http.server.*` / `http.client.*` from the OpenTelemetry instrumentors | no | yes |

None of the Prometheus series is forwarded to OTLP by the application. The
HTTP traffic is described by both pipelines under different names
(`http_request_duration_seconds` against `http.server.duration`), so a backend
that receives both counts every request twice: ingest one of the two families.
The runtime gauges are left out of the multiprocess aggregate on purpose
(`PROMETHEUS_MULTIPROC_DIR`, below), so a Collector that scrapes a
multi-worker deployment does not see them either.

**Getting the Prometheus series into an OTLP backend.** Run an OpenTelemetry
Collector with the `prometheus` receiver scraping `/metrics` and an OTLP
exporter. This covers every core and plugin series, reads the same aggregate a
Prometheus server would (so multiprocess mode keeps working), and adds nothing
to the application process:

```yaml title="otel-collector.yaml"
receivers:
  prometheus:
    config:
      scrape_configs:
        - job_name: baselith-core        # becomes the service.name resource attribute
          metrics_path: /metrics
          scrape_interval: 15s
          static_configs:
            - targets: ["api:8000"]
          # /metrics wants the admin basic auth by default (METRICS_AUTH_REQUIRED).
          # Leave this block out only if you set METRICS_AUTH_REQUIRED=false on a
          # network that only the Collector can reach.
          basic_auth:
            username: admin
            password_file: /etc/otelcol/secrets/admin_password

processors:
  batch: {}

exporters:
  otlp:
    endpoint: otel-backend:4317          # your OTLP/gRPC backend; use tls: for https

service:
  pipelines:
    metrics:
      receivers: [prometheus]
      processors: [batch]
      exporters: [otlp]
```

Notes on the recipe:

- `job_name` becomes `service.name` on the exported metrics. The application's
  own `service.name` is `baselith-core`, so using that job name lets a backend
  join the scraped metrics to the traces and logs of the same service.
- The Collector accepts the Prometheus scrape syntax as is, but it expands
  `$` as an environment reference: write a literal `$` as `$$`. Reading the
  password from a file (`password_file`) keeps it out of the Collector's
  configuration, which is why the recipe uses it.
- Metric names arrive as exposed (`http_requests_total`, not
  `http.server.*`), and labels stay labels. The `tenant` label is already
  bounded at the source: only tenants in `METRICS_TENANT_LABEL_ALLOWLIST` appear
  by id, every other tenant collapses to `other`.
- With `TELEMETRY_METRICS_ENABLED=true` on the application **and** this
  Collector, route only one of the two HTTP families to the backend (see
  above). The usual choice is to leave `TELEMETRY_METRICS_ENABLED=false` and
  push traces and logs from the application while the Collector carries the
  metrics.

!!! note "Not verified here"
    The recipe follows the Collector's documented `prometheus` receiver and
    `otlp` exporter configuration; it has not been run against a live
    Collector in this repository's tests. Newer Collector releases also spell
    the exporter `otlp_grpc`; use `otlphttp` with the HTTP port (4318) instead
    if your backend only takes OTLP/HTTP.

### LLM observability backends (OpenInference)

Backends like **Arize Phoenix** read OpenInference attribute names
(`openinference.span.kind`, `llm.model_name`, `llm.token_count.*`) rather
than the OTel `gen_ai.*` conventions the LLM spans already carry. Set
`BASELITH_OPENINFERENCE_ENABLED=true` and the LLM service adds both families
to the **same spans**, so you point the existing OTLP exporter
(`TELEMETRY_OTEL_ENDPOINT`) at such a backend and traces light up — no second
pipeline, no extra instrumentation:

```env
TELEMETRY_ENABLED=true
TELEMETRY_OTEL_ENDPOINT=http://phoenix:4317

# OpenInference identity/token attributes on LLM spans
BASELITH_OPENINFERENCE_ENABLED=true

# ONLY where prompt/completion text may leave the process: captures
# input.value/output.value (truncated to 4096 chars). Prompts carry PII.
BASELITH_OPENINFERENCE_CAPTURE_CONTENT=true
```

Content capture is deliberately a second switch — prompts routinely contain
user PII and span storage outlives the request. Streaming spans capture the
prompt side only. Details in
[Observability › OpenInference enrichment](../core-modules/observability-module.md#openinference-enrichment-openinferencepy).

---

## Metrics

Metrics are numerical values aggregated over time. They are ideal for monitoring trends, alerting, and capacity planning.

### Metric Types

| Type          | Use                 | Example            |
| ------------- | ------------------- | ------------------ |
| **Counter**   | Cumulative count    | Total requests     |
| **Gauge**     | Instantaneous value | Active connections |
| **Histogram** | Value distribution  | Request latency    |

### Built-in metrics

The framework pre-defines its Prometheus instruments in
`baselith/core/observability/metrics.py`. **The framework's own metric names use
the `mas_` prefix** (e.g. `mas_chat_requests_total`, `mas_llm_errors_total`);
LLM call latency, tokens and cost use the OTel Gen AI semantic-convention names
(`gen_ai_client_operation_duration_seconds`, `gen_ai_client_token_usage`,
`gen_ai_client_cost_usd_total`). Import and use them directly:

```python
from baselith.core.observability.metrics import (
    CHAT_REQUESTS_TOTAL,        # mas_chat_requests_total
    GEN_AI_OPERATION_DURATION,  # gen_ai_client_operation_duration_seconds
    LLM_ERRORS_TOTAL,           # mas_llm_errors_total
    LLM_FALLBACK_SERVED_TOTAL,  # mas_llm_fallback_served_total
)
```

`LLM_LATENCY_SECONDS`, `LLM_REQUESTS_TOTAL`, `LLM_TOKENS_TOTAL` and eleven other
constants that nothing ever incremented are deprecated since 1.10 (removed in
2.0): reading one warns and registers it on first access, and they no longer
appear on a scrape otherwise. The list and the replacements are in
[Observability › Prometheus Metrics](../core-modules/observability-module.md#prometheus-metrics).

Guardrail layers are instrumented too — `mas_guardrail_blocks_total`,
`mas_guardrail_redactions_total`, `mas_guardrail_latency_seconds` (all
labelled by `layer`) and `mas_tool_rate_limited_total` — see
[Observability › Guardrail metrics](../core-modules/observability-module.md#guardrail-metrics).

Every log record emitted through the structlog pipeline also increments
`mas_log_records_total{level}` — an error-rate signal that outlives any log
viewer's retention window, so an alert can fire on a spike (e.g.
`rate(mas_log_records_total{level="ERROR"}[5m])`) even after the lines
themselves have scrolled out of a bounded tail.

Update notices are exported as `baselith_update_available{component,security}`
(no `mas_` prefix) — `1` while a framework or plugin update is available.
One-click update runs add `baselith_update_run_total{subject,outcome}`,
`baselith_update_run_inflight_age_seconds{subject}` and
`baselith_update_rollback_failed_runs{subject}`, swept from the run store by
the API workers (the updater is not scraped). See
[Plugin Updates › Metric and alerts](../core-modules/plugin-updates.md#metric-and-alerts).

Saturation and dependency health are exported as gauges read at scrape time:
`baselith_db_pool_{size,in_use,waiting,max_size}{pool}` for the database pool,
`baselith_circuit_breaker_state{breaker}` (`0` closed, `1` half-open, `2` open)
for the registered circuit breakers, and
`baselith_event_bridge_{queued,oldest_queued_age_seconds,healthy}{bridge}` for
routed event bridges. They are not served under `PROMETHEUS_MULTIPROC_DIR`; see
[Observability › Runtime state gauges](../core-modules/observability-module.md#runtime-state-gauges).

The state of the task queue is exported as `baselith_queue_*`, in every mode. What the
**jobs** count is not on this endpoint but on the worker's own. Both are in
[Task Queue › Worker Monitoring](../core-modules/task-queue.md#the-queue-on-the-apis-metrics).

### HTTP RED metrics (automatic)

Every HTTP request is instrumented automatically by
`baselith.core.middleware.http_metrics.HTTPMetricsMiddleware` — a pure-ASGI middleware
wired as the outermost layer in `create_app()`. It emits the three golden
"RED" signals on the standard Prometheus names (no `mas_` prefix, so community
dashboards and SLO rules apply unchanged):

| Metric | Type | Labels | Meaning |
| ------ | ---- | ------ | ------- |
| `http_requests_total` | Counter | `method`, `route`, `status` | Request **R**ate + **E**rrors |
| `http_request_duration_seconds` | Histogram | `method`, `route` | **D**uration |
| `http_requests_in_progress` | Gauge | `method` | In-flight (saturation) |

The `route` label is the matched **path template** (e.g.
`/api/plugins/{plugin_name}`), taken from the matched route's compiled
`path_format` (FastAPI injects `scope["route"]`) — never the raw URL — so
per-id paths collapse to one series; plain Starlette routes without
`scope["route"]` fall back to a reconstruction from `scope["path_params"]`. Below a
mount (a plugin's static files or SPA) the label is the mount path and a
placeholder, `/<plugin>/{path}`, whatever was requested. Unmatched requests (404
scans) bucket under `__unmatched__` and unusual verbs under `OTHER`, keeping
cardinality bounded regardless of traffic. The `/metrics` and `/static` paths
are excluded. These series feed the availability/latency SLO recording +
burn-rate alert rules under `deploy/prometheus/`.

### Creating Custom Metrics

There is no `create_counter`/`create_histogram`/`create_gauge` helper; define
custom metrics with `prometheus_client` directly (they register on the default
collector and are exposed on the same `/metrics` endpoint):

```python
from prometheus_client import Counter, Histogram, Gauge

# Counter: increments monotonically
request_counter = Counter(
    "my_plugin_requests_total",
    "Total requests processed by my plugin",
    labelnames=["endpoint", "status"],
)

# Histogram: distribution of values (e.g., latencies)
latency_histogram = Histogram(
    "my_plugin_latency_seconds",
    "Request latency in seconds",
    labelnames=["operation"],
    buckets=[0.01, 0.05, 0.1, 0.5, 1.0, 5.0],  # Custom buckets
)

# Gauge: value that goes up and down
active_connections = Gauge(
    "my_plugin_active_connections",
    "Current number of active connections",
)

# Usage
async def handle_request(endpoint: str):
    active_connections.inc()  # Connection open

    start_time = time.time()
    try:
        result = await process()
        request_counter.labels(endpoint=endpoint, status="success").inc()
        return result
    except Exception:
        request_counter.labels(endpoint=endpoint, status="error").inc()
        raise
    finally:
        duration = time.time() - start_time
        latency_histogram.labels(operation=endpoint).observe(duration)
        active_connections.dec()  # Connection closed
```

### Prometheus Endpoint

Metrics are exposed automatically:

```bash
curl http://localhost:8000/metrics
```

**Example Output:**

```text
# HELP my_plugin_requests_total Total requests processed by my plugin
# TYPE my_plugin_requests_total counter
my_plugin_requests_total{endpoint="/api/chat",status="success"} 1247
my_plugin_requests_total{endpoint="/api/chat",status="error"} 23

# HELP my_plugin_latency_seconds Request latency in seconds
# TYPE my_plugin_latency_seconds histogram
my_plugin_latency_seconds_bucket{operation="/api/chat",le="0.1"} 812
my_plugin_latency_seconds_bucket{operation="/api/chat",le="0.5"} 1180
my_plugin_latency_seconds_bucket{operation="/api/chat",le="+Inf"} 1270
my_plugin_latency_seconds_sum{operation="/api/chat"} 312.45
my_plugin_latency_seconds_count{operation="/api/chat"} 1270
```

### Grafana Dashboard

Configure Prometheus as a data source in Grafana and use PromQL queries:

```promql
# Request rate per second (last 5 minutes)
rate(my_plugin_requests_total[5m])

# p95 Latency
histogram_quantile(0.95, rate(my_plugin_latency_seconds_bucket[5m]))

# Error rate
sum(rate(my_plugin_requests_total{status="error"}[5m])) / sum(rate(my_plugin_requests_total[5m]))
```

---

## Error Tracking (Sentry)

For production systems, real-time error tracking is essential to capture unhandled exceptions and monitor application performance. BaselithCore integrates natively with **Sentry**.

### Why use Sentry

While logs capture "what happened", Sentry provides:

- **Automatic Grouping**: Identical errors are grouped to reduce noise.
- **Breadcrumbs**: A timeline of events leading up to an error (which logger or service, at what level, when).
- **Environment Context**: Browser, OS, and server version information.
- **Performance Monitoring**: Distributed tracing integrated with error reports.

### Sentry Configuration

Sentry is automatically initialized if a DSN is provided in the configuration.
Without a DSN the SDK is never imported (it costs ~36 ms and ~9 MB in every
worker process), so a deployment that does not use Sentry pays nothing for it.

```env title=".env"
# Sentry Data Source Name
SENTRY_DSN=https://your-public-key@o0.ingest.sentry.io/project-id

# Trace sample rate (default 0.1 = 10%). Raise to 1.0 only for short
# investigations or in pre-prod — 100% sampling has measurable cost.
SENTRY_TRACES_SAMPLE_RATE=0.1
# Profiling defaults to 0.0 (off). The profiler samples the interpreter at
# ~100 Hz for every profiled transaction, which is real CPU on a pod sized
# around one core, and it answers a question you only ask during an
# investigation. Raise it for the investigation, then put it back.
SENTRY_PROFILES_SAMPLE_RATE=0.0
# Send the text of errors, logs and extras, masked. See "What an event holds".
SENTRY_SEND_CONTENT=false
```

sentry-sdk 2 and 3 are both supported.

#### What an event holds

An agent's variables, messages and errors are made of what people asked it, what
it read and what it answered. None of that is a credential, so no list of names
finds it. By default an event therefore says **where** something failed, never what
was being handled:

| Sent | Not sent |
| --- | --- |
| The exception class, and every frame: file, function, line and source lines | The exception's message, and the values of local variables |
| The logger, file and line of a log record, and its level | Its text |
| Breadcrumbs: category, level, time, HTTP method and status | Their message, URLs, queries |
| The method and route of the request, and headers such as `User-Agent` | URL, query string, cookies, body, every other header |
| Spans: operation, timing, status, database system | Their description, SQL, cache keys, prompts and answers |
| Numbers and booleans passed as `extra`; your tags, masked | Text passed as `extra`, contexts you set, the user |

Text that is withheld reads `[WITHHELD]`. The full message of an error is in the
application log, under the same time and trace id.

`SENTRY_SEND_CONTENT=true` sends the text too: exception messages, log lines, local
variables, breadcrumbs, URLs, extras and contexts, after the same masking as the
logs. Credentials and e-mail addresses are masked, and everything else people typed
is sent. Turn it on only if your agreement with Sentry (or your own Sentry server)
covers that content. A local variable whose name contains `header` is replaced
whole, because whoever runs a model gateway chooses the names of its headers.
Request bodies are not sent in either mode.

Masking reads the same keyword list as log masking (see
[Log masking](../core-modules/observability-module.md#log-masking)), so a name
masked in the logs is masked in Sentry too.

On sentry-sdk 3, `SENTRY_PROFILES_SAMPLE_RATE` is drawn once per process instead
of once per transaction: with `0.1`, one worker process in ten profiles all of its
traces.

Sentry's integrations for the model SDKs and agent libraries (OpenAI, Anthropic,
Google Gen AI, Cohere, Hugging Face, LangChain, LangGraph, Pydantic AI) are not
enabled: turning one on imports the SDK it patches, about 90 MiB on a deployment
that uses neither OpenAI nor Anthropic. Model calls are traced by the framework's
own telemetry.

### Advanced Usage

For manual error capture within your plugins:

```python
import sentry_sdk
from baselith.core.observability import get_logger

logger = get_logger(__name__)

async def risky_operation():
    try:
        await do_work()
    except Exception as e:
        # Extra context for Sentry
        with sentry_sdk.new_scope() as scope:
            scope.set_tag("operation_type", "critical")
            sentry_sdk.capture_exception(e)

        logger.error(f"Operation failed: {e}")
```

---

## Structured Logging

BaselithCore transforms standard logging into a powerful diagnostic tool. By using structured JSON in production and enhanced, colorized output in development, you gain immediate clarity into system behavior.

### Unified Logging Pipeline

The framework automatically unifies all system logs. Whether a message comes from your plugin, the core orchestrator, or third-party libraries like **Uvicorn**, it will be processed through the same pipeline, enriched with the same metadata, and rendered with the same professional style.

### Creating a Logger

Always use the framework-specific `get_logger` function. This ensures your logs are correctly integrated into the unified pipeline.

```python
from baselith.core.observability import get_logger

# Create logger with module name
logger = get_logger(__name__)

# Log with structured context
logger.info(
    "Processing request",
    user_id="user-456",
    action="chat_completion"
)
```

### Enhanced Development Output

In development mode (`LOG_JSON=false`), BaselithCore integrates with **Rich** to provide:

- **Color-coded levels**: Immediate visual distinction between INFO, WARNING, and ERROR.
- **Prettified Tracebacks**: Deeply readable error reports with syntax highlighting.
- **Consistent Timestamps**: Clean, human-readable time formats.
- **Automatic Alignment**: Aligned log messages and metadata for better scanning.

### Log Context Binding

Use `bind_context` to automatically add metadata to every log message within a specific scope (e.g., a function or a request).

```python
from baselith.core.observability.logging import bind_context

async def process_user_data(user_id: str):
    with bind_context(user_id=user_id):
        # All logs inside this block will automatically include 'user_id'
        logger.info("Starting process")
        await execute_logic()
        logger.info("Process complete")
```

Blocks can be nested. When an inner block binds a key the outer one already bound, the
outer value is back once the inner block ends.

### JSON Output

Logs are emitted in structured JSON format:

```json
{
  "timestamp": "2024-01-20T10:30:00.123456Z",
  "level": "info",
  "event": "Processing request",
  "request_id": "abc123",
  "user_id": "user-456",
  "tenant_id": "tenant-789",
  "action": "chat_completion",
  "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
  "span_id": "00f067aa0ba902b7",
  "trace_flags": "01"
}
```

**Advantages:**

- Easily indexed by systems like Elasticsearch or Loki
- Correlatable with trace_id
- Filterable by specific field

!!! tip "Automatic trace ↔ log correlation"
    When telemetry is enabled, every log line written inside a span carries
    the span's `trace_id` and `span_id` (W3C hex) and `trace_flags` (`01`
    sampled, `00` not, so a reader knows whether a waterfall exists) — no
    manual plumbing. That includes lines the application does not write
    itself: uvicorn's access line, `httpx` and other libraries are stamped
    with the trace and the `request_id` where the record is created. Click
    straight from a log line in Loki to the trace in Tempo/Jaeger. Nothing is
    added when no span is active or the OTel SDK is absent. See
    [Log ↔ trace correlation](../core-modules/observability-module.md#distributed-tracing-opentelemetry).

!!! info "The file sink writes JSON lines"
    `BASELITH_LOG_DIR/app.log`, the file sink `ensure_logging_configured()`
    installs, holds one JSON object per line with the same fields and
    redaction as the console, written off the event loop. Earlier releases
    wrote the event dict's Python `repr` there; re-point a shipper that parsed
    that format.

### Log Levels

| Level      | When to Use                       |
| ---------- | --------------------------------- |
| `DEBUG`    | Technical details for development |
| `INFO`     | Normal business flow events       |
| `WARNING`  | Anomalous situations but handled  |
| `ERROR`    | Errors impacting functionality    |
| `CRITICAL` | System non-operational            |

---

## Custom Configuration via YAML

For advanced scenarios where you need granular control over the underlying logging engine (Uvicorn, FastAPI, and standard library loggers), BaselithCore supports a standalone YAML configuration file.

### Using `log_config.yaml`

By placing a `log_config.yaml` file in your project root, you can override how the system handles different loggers. This is particularly useful for production environments where you might want to silence specific library noises or redirect certain levels to different handlers.

**Example `log_config.yaml`:**

```yaml
version: 1
disable_existing_loggers: false
formatters:
  structlog_formatter:
    format: '%(message)s'
handlers:
  console:
    class: logging.StreamHandler
    formatter: structlog_formatter
    stream: ext://sys.stdout
loggers:
  uvicorn:
    handlers: [console]
    level: INFO
    propagate: false
  uvicorn.error:
    level: INFO
  uvicorn.access:
    handlers: [console]
    level: WARNING
    propagate: false
root:
  level: INFO
  handlers: [console]
```

### Manual Usage with Uvicorn

If you are running the server manually via `uvicorn` instead of using the `baselith run` command, you can specify this configuration explicitly:

```bash
uvicorn backend:app --log-config log_config.yaml
```

!!! note "CLI Synchronization"
    `baselith run` passes its `--log-level` flag (default `info`) straight to uvicorn; the application's own structlog pipeline reads `LOG_LEVEL_CONSOLE`, `LOG_LEVEL_FILE` and `LOG_JSON` from `.env`. The `get_log_config()` helper (`baselith/core/observability/logging/__init__.py`) builds a uvicorn-compatible dict from `LOG_LEVEL_CONSOLE` and `LOG_JSON` for `uvicorn.run(..., log_config=get_log_config())` setups. `log_config.yaml` is reserved for manual overrides or complex custom deployments.

### Changing the level at runtime

`LOG_LEVEL_CONSOLE` is read once, at `configure_logging()` time — changing it
means a restart. For an incident where a process is already running,
`baselith.core.observability.logging` also exposes:

```python
from baselith.core.observability.logging import get_log_level, set_log_level

set_log_level("DEBUG")   # raises ValueError on an unknown level name
get_log_level()           # -> "DEBUG"
```

This works with no re-configuration because `structlog.stdlib.filter_by_level`
(already in the processor chain `configure_logging()` builds) reads the
underlying stdlib logger's *current* effective level on every call — `set_log_level`
is a plain `Logger.setLevel()` under a validated name. Pass `logger_name` to
scope the change to one logger instead of the root. The change is in-process
only (nothing is persisted), so a restart reverts to `LOG_LEVEL_CONSOLE`.

---

## Alerting

Configure alerts to be proactively notified of issues.

### Prometheus Alerting Rules

BaselithCore includes a pre-configured set of production alert rules in `deploy/prometheus/alert-rules.yml`. These rules cover high error rates, latency, and resource saturation.

To load these rules, ensure your `prometheus.yml` includes:

```yaml
rule_files:
  - 'alert-rules.yml'
  - 'slo-rules.yml'
```

The Helm chart's `PrometheusRule` (`prometheusRule.enabled`) carries the
deployment-level alerts. Its two LLM alerts read only series the code emits:
`BaselithcoreLlmErrorRatio` divides `mas_llm_errors_total` (budget and quota
refusals excluded) by those failures plus
`gen_ai_client_operation_duration_seconds_count`, and
`BaselithcoreLlmServedByFallback` divides `mas_llm_fallback_served_total` by
that `_count`; embedding calls are excluded from both.

`python scripts/check_metric_names.py` fails when a rule, in the chart or in
`deploy/prometheus/`, or a panel in `grafana/dashboards/` names a metric the code
does not register and emit. It reads the metrics from the source, so a new one
needs no entry anywhere; `--list` prints the names a query can use.

The Helm chart's `PrometheusRule` also ships an update-notice group built on
`baselith_update_available`: `BaselithcoreUpdateAvailable` (info, `for: 1h`) and
`BaselithcoreSecurityUpdateAvailable` (warning, `for: 5m`), plus two alerts on
update runs: `BaselithcoreUpdateRollbackFailed` (critical, `for: 5m`, a run of
a subject ended `rollback_failed`) and `BaselithcoreUpdateRunStuck` (warning,
`for: 10m`, a run has not changed state for over an hour). Silence any of them
via `prometheusRule.disabledAlerts`.

### SLOs & Error-Budget Alerting

`deploy/prometheus/slo-rules.yml` defines formal Service Level Objectives and
error-budget burn-rate alerts (Google SRE multi-window, multi-burn-rate):

| SLO | Target | Budget |
|---|---|---|
| Availability | 99.9% non-5xx | 0.1% of requests |
| Latency | 99% served < 1s | 1% of requests |
| Chat | under 5% of chats fail | see [below](#chats-that-fail) |

Recording rules expose the SLIs (`slo:http_error_ratio:rate5m/30m/1h/6h`,
`slo:http_latency_slow_ratio:rate5m/1h`, `slo:chat_failure_ratio:rate5m/1h`). Alerts:

- `ErrorBudgetBurnFast` (critical/page) — >14.4× burn over 5m **and** 1h
  (30-day budget gone in ~2 days).
- `ErrorBudgetBurnSlow` (warning/ticket) — >6× burn over 30m **and** 6h.
- `LatencyBudgetBurnFast` — fast burn of the 1s latency budget.
- `HighApiLatencyP99` — P99 > 4s for 5m.

Each burn alert also wants more than two failed (or slow) requests in its long
window: on a quiet service a single one is a large share of the traffic. There is
no minimum on the traffic itself, so an outage that only a few requests meet still
pages. With no traffic both ratios are 0.

Validate after edits with `promtool check rules deploy/prometheus/slo-rules.yml`.
The files in `deploy/prometheus/tests/` run these rules and the Helm chart's over
idle, low and high traffic; the header of `http-rules.test.yml` has the command, and
`tests/unit/test_prometheus_rules.py` runs them wherever `promtool` is installed.

#### Chats that fail

A chat whose model is down answers HTTP 200 with `error: true` in the body, so the
availability SLI stays at 100% through the whole outage. Its own alert reads
`mas_chat_request_errors_total` over `mas_chat_requests_total`:

| Alert | Condition | For | Severity |
|---|---|---|---|
| `ChatFailureRatioHigh` (compose) | more than 5% of chats failed over 5m **and** 1h, and more than two in the hour | 2m | critical |
| `BaselithcoreChatFailureRatio` (Helm) | more than `prometheusRule.thresholds.chatFailureRatio` (0.05) over 10m | 15m | critical |

Both hold on a quiet service: one failed chat fires neither. Blocked prompts,
invalid requests, a run that is still going and budget caps are not counted as
failures (the `reason` label tells them apart). Start from that label:
`provider_unavailable` is the model or another service, `run_failed` is the run.

The shipped rules (`deploy/prometheus/alert-rules.yml`, group
`baselith-core-alerts`):

| Alert | Condition | For | Severity |
|---|---|---|---|
| `HighErrorRate` | 5xx share of `http_requests_total` > 5%, and more than two 5xx in 5 minutes | 2m | critical |
| `HighApiLatency` | p95 of `http_request_duration_seconds` > 2s | 2m | warning |
| `HighCpuUsage` | `process_cpu_seconds_total` rate > 80% | 5m | warning |
| `HighMemoryUsage` | resident memory > 85% of the `api` container limit in `compose.prod.yaml` (4 GiB) | 5m | warning |

A second group, `baselith-core-quality`, pages on answer quality — see
[Alerting on answer quality](#alerting-on-answer-quality).

```yaml title="deploy/prometheus/alert-rules.yml (excerpt)"
groups:
  - name: baselith-core-alerts
    rules:
      - alert: HighErrorRate
        expr: |
          sum(rate(http_requests_total{status=~"5.."}[5m]))
          / sum(rate(http_requests_total[5m])) > 0.05
          and
          sum(increase(http_requests_total{status=~"5.."}[5m])) > 2
        for: 2m
        labels:
          severity: critical
        annotations:
          summary: "High HTTP error rate"

      - alert: HighApiLatency
        expr: histogram_quantile(0.95, sum(rate(http_request_duration_seconds_bucket[5m])) by (le)) > 2.0
        for: 2m
        labels:
          severity: warning
        annotations:
          summary: "High API Latency on {{ $labels.instance }}"
```

### Queue, pool and recovery

What no request shows: a queue that has stopped, callers waiting for a connection, a
dependency cut off, work that was given up. Group `baselith-core-runtime` of
`deploy/prometheus/alert-rules.yml` and group `<release>-runtime` of the chart are the
same seven rules. All are warnings.

| Alert (the chart adds `Baselithcore`) | Condition | For |
|---|---|---|
| `QueueStalled` | the next job has waited more than 600 s (`prometheusRule.thresholds.queueStalledSeconds`) and no job was taken for 10 minutes | 5m |
| `QueueStatsUnavailable` | the API cannot read the queue's Redis, so the alert above is blind | 10m |
| `DbPoolWaiting` | callers queued for a database connection | 5m |
| `CircuitBreakerOpen` | a breaker that keeps opening: each trial call fails | 10m |
| `WebhookOutboxDead` | webhook events that will not be sent again | 10m |
| `RunEventsBridgeDown` | Redis does not answer the run-events bridge: cancels and events of runs in other processes may not arrive | 5m |
| `RunResumeExhausted` | crash recovery closed a run as failed, after as many attempts as allowed | at once |

- A long queue that moves does not fire `QueueStalled`, and neither does an empty one.
  With a single worker whose jobs run for longer than ten minutes the queue stands still
  while it works: raise the threshold above the longest job.
- A breaker that opened once does not fire, whether it recovered or nobody called again.
- `DbPoolWaiting` and `CircuitBreakerOpen` read gauges that
  [do not exist with `PROMETHEUS_MULTIPROC_DIR`](../core-modules/observability-module.md#runtime-state-gauges).
  An API with several processes per pod (`WEB_CONCURRENCY` above 1) never fires them;
  scale with replicas instead to keep them. The worker's jobs do not report them either.
- `baselith_telemetry_spans_dropped_total` has no alert: lost spans cost a trace, not
  work. A rise of `{reason="export_failed"}` or `{reason="flush_timeout"}` is a collector
  to look at.

Each rule is tested firing and not firing in
`deploy/prometheus/tests/runtime-rules.test.yml`.

### Alerting on answer quality

Online evaluation ([Evaluation › Online evaluation](../core-modules/evaluation.md#online-evaluation))
catches the failures no error alert sees: every request succeeds, the answers
just got worse. Its rolling quality monitor decides (floor, trailing
reference, hysteresis — the `EVAL_ONLINE_*` settings); the shipped rules page
on its verdict rather than re-deriving a threshold:

| Alert (compose / Helm) | Condition | For | Severity |
|---|---|---|---|
| `AnswerQualityDegraded` / `BaselithcoreAnswerQualityDegraded` | `max by (intent, source) (mas_eval_online_degraded) == 1` | 5m | warning |
| `OnlineEvalMonitorFailing` / `BaselithcoreOnlineEvalMonitorFailing` | `rate(mas_eval_online_failures_total{stage=~"fleet\|monitor"}[10m]) > 0` | 15m | warning |

The second alert exists because a blind monitor reads exactly like a healthy
one: with the fleet monitor the windows live in Redis, and while Redis refuses
the scores nothing degrades and nothing recovers. Both Helm alerts can be
silenced through `prometheusRule.disabledAlerts`; with online evaluation off the
series do not exist and the rules stay silent.

With `CACHE_BACKEND=redis` the monitor is fleet-wide: one elected worker
decides and every worker mirrors the verdict on the gauge, so the alert fires
once per intent, not once per worker. The same transitions reach
[webhook](../core-modules/webhooks.md) subscribers of `evaluation.degraded` /
`evaluation.recovered` in `EVAL_ONLINE_WEBHOOK_TENANT` — the route to an
on-call tool that does not go through Alertmanager.

The **Agentic Metrics** dashboard (`grafana/dashboards/agentic-metrics.json`)
has an *Online Evaluation Quality* row: the 15-minute mean check score per
intent (`mas_eval_online_score`) and a state timeline of
`mas_eval_online_degraded`. Its *Failed Chats* stat is the chat failure ratio above.

### Notification Integration

Configure alertmanager to send notifications to:

- Slack
- PagerDuty
- Email
- Telegram

---

## Complete Configuration

```env title=".env"
# Logging
LOG_LEVEL_CONSOLE=INFO  # DEBUG|INFO|WARNING|ERROR|CRITICAL (console handler)
LOG_LEVEL_FILE=INFO     # DEBUG|INFO|WARNING|ERROR|CRITICAL (file handler)
LOG_JSON=true           # true = structured JSON; false = Rich console output
LOG_MASKING_ENABLED=true

# Tracing / Telemetry (OpenTelemetry → OTLP: traces, metrics, logs)
TELEMETRY_ENABLED=true
TELEMETRY_OTEL_ENDPOINT=http://jaeger:4317
TELEMETRY_TRACES_SAMPLE_RATE=0.1   # 0.0–1.0 head sampling (the production default when unset)
TELEMETRY_METRICS_ENABLED=false    # OTLP push of the instrumentors' HTTP metrics only (Prometheus /metrics always on)
TELEMETRY_LOGS_ENABLED=false       # OTLP log push (stdout logging always on)
TELEMETRY_OTEL_PROTOCOL=grpc       # or http/protobuf (endpoint port becomes 4318)
TELEMETRY_CONSOLE_EXPORT=false
DEPLOYMENT_ENVIRONMENT=production
SERVICE_VERSION=

# OpenInference enrichment on LLM spans (Phoenix/Arize; both off by default)
BASELITH_OPENINFERENCE_ENABLED=false
BASELITH_OPENINFERENCE_CAPTURE_CONTENT=false   # prompt/completion text — PII

# Error tracking (Sentry)
SENTRY_DSN=
SENTRY_TRACES_SAMPLE_RATE=0.1
SENTRY_PROFILES_SAMPLE_RATE=0.0   # off by default; raise per investigation
```

!!! note "Prometheus `/metrics`"
    The Prometheus metrics endpoint is mounted by the API at `/metrics` (see
    `baselith/plugins/api_routers/metrics.py`); there is no separate `METRICS_PORT`. Access
    it on the same host/port as the backend.

    **Auth** — the endpoint requires basic auth by default: the scrape-only
    `METRICS_USERNAME`/`METRICS_PASSWORD` pair, or the admin one. Both Compose
    stacks scrape with the first ([setup](deployment.md#prometheus-metrics)). Either give
    the scraper credentials (Helm: `serviceMonitor.basicAuth.secretName`;
    plain Prometheus: `basic_auth` in the scrape config) or set
    `METRICS_AUTH_REQUIRED=false` when the endpoint is only reachable from
    the scrape network (e.g. restricted by NetworkPolicy).

    **Multiple workers** — with `WEB_CONCURRENCY>1` each uvicorn worker holds
    its own registry, so a scrape would read one arbitrary process. Set
    `PROMETHEUS_MULTIPROC_DIR` (e.g. `/tmp/prometheus`, the directory must
    be writable) to aggregate across workers via `MultiProcessCollector`.
    The Helm chart wires both automatically when `webConcurrency > 1`.

    The directory is housekept for you
    (`baselith.core.observability._multiproc`): it is **created when
    missing** (a fresh container used to die at import with a bare
    `FileNotFoundError` from `prometheus_client`); the **previous run's
    metric files are removed once, by the supervising process** (only files
    named as `prometheus_client` names them, `counter_<pid>.db`,
    `histogram_<pid>.db`, `summary_<pid>.db`, `gauge_<mode>_<pid>.db`; another
    `.db` file kept in that directory is not touched) — the image
    `CMD`, `python backend.py` and `baselith run` do it before any worker
    exists, a worker never does, because it would erase its siblings' files —
    so a restarted container does not resume the old counters; and a worker
    that starts **drops the live-gauge files of workers that no longer run**
    (a worker recycled by `UVICORN_LIMIT_MAX_REQUESTS`, or respawned after a
    crash). Counter and histogram files of dead workers are kept on purpose:
    they are that worker's share of the running totals, and removing them would
    make a counter go backwards at every recycle.
    `http_requests_in_progress` is a `livesum` gauge: one series per method,
    summed over the live workers, instead of one `pid`-labelled series per
    worker that ever ran (a recycled worker's last value used to stay in the
    exposition for good). Dashboards that read `sum(http_requests_in_progress)`
    are unaffected; one that grouped by `pid` now sees a single series. The
    directory must belong to one container: two containers sharing it would
    clear each other's files.

    **The `Host` header, on Kubernetes** — Prometheus derives the HTTP `Host`
    from the target address, and a `ServiceMonitor` endpoint has no field to
    override it, so the operator's pod-IP target scrapes with
    `Host: <pod-ip>`. With `TRUSTED_HOSTS` set (and `APP_ENV=production`
    requires it) `TrustedHostMiddleware` answers **400** and the target stays
    down forever — the app is healthy, `/metrics` works through the ingress,
    and the only symptom is 400s in the log. The chart's
    `serviceMonitor.trustPodIP` (default on) adds the pod's own IP to
    `TRUSTED_HOSTS` via the downward API. Rewriting `__address__` to the
    Service instead would collapse every replica onto one target, so the pod
    IP has to be a name the app accepts.

---

## Troubleshooting with Observability

### Problem: Slow Requests

1. **Open Jaeger** and search by the tag `baselith.request_id=<id>` — the
   `X-Request-ID` a caller quotes is an attribute of the server span. A client
   that kept the `traceresponse` response header, or an error body's
   `trace_id`, can open the trace by id directly
2. **Identify the longest span** (usually LLM or DB)
3. **Check metrics** to confirm if it's a pattern
4. **Solution**: Cache, query optimization, or scaling

### Problem: Intermittent Errors

1. **Search logs** filtering by `level=error`
2. **Find the trace_id** in the log
3. **Open trace in Jaeger** to see full context
4. **Analyze spans** to understand the sequence of events

### Problem: Memory Leak

1. **Monitor gauge** `process_resident_memory_bytes`
2. **Create alert** if it grows beyond threshold
3. **Correlate with trace** to identify problematic operations

### Problem: Audit Chain Reports Tampering

1. **Run** `verify_chain()` on the audit sink and note the first failing `seq`
2. **If the reason is** *"prev_hash does not match the preceding entry_hash"* and
   two rows share a `prev_hash`, the chain forked rather than being edited: every
   worker process appends to the same SQLite file, and releases before the fix
   let two of them read the same head
3. **Current releases** serialize appends across processes with a
   `BEGIN IMMEDIATE` transaction, so new rows cannot fork
4. **Solution**: archive the database at a chain boundary and start a fresh one —
   see [Audit Trail › Tamper evidence](../core-modules/audit-trail.md#tamper-evidence)

---

## Best Practices

!!! tip "Naming Conventions"
    Use consistent metric names:
    - `{service}_{component}_{metric}_total` for counters
    - `{service}_{component}_{metric}_seconds` for latencies

!!! tip "Label Cardinality"
    Avoid high cardinality labels (e.g., user_id in every metric). Use labels like `status`, `endpoint`, `method`.

!!! warning "Log Verbosity"
    In production use `LOG_LEVEL_CONSOLE=WARNING` (and `LOG_LEVEL_FILE` to match) to reduce log volume. Tracing captures details anyway.

!!! tip "Correlation IDs"
    Always propagate `request_id` and `trace_id` to correlate logs, metrics, and traces of the same request.
