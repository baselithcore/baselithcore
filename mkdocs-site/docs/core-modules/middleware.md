---
title: Middleware & Auth Dependencies
description: Pure-ASGI middleware stack and authentication dependencies
---

The `baselith/core/middleware` module provides the HTTP middleware stack and the
authentication/authorization dependencies used by the FastAPI surface. Every
middleware is written as **pure ASGI** (`async def __call__(scope, receive,
send)`) — never `BaseHTTPMiddleware`, which would wrap each request in an extra
anyio task and break streaming and cancellation.

## Overview

```mermaid
graph TB
    subgraph MW["baselith/core/middleware"]
        Metrics[HTTPMetricsMiddleware]
        ReqId[RequestIdMiddleware]
        SecHdr[SecurityHeadersMiddleware]
        CORS[CORSMiddleware]
        Unhandled[UnhandledErrorMiddleware]
        Size[RequestSizeLimitMiddleware]
        CSRF[CSRFOriginMiddleware]
        Quota[QuotaMiddleware]
        PlugCtx[PluginContextMiddleware]
        Tenant[TenantMiddleware]
        PlugAct[PluginActivationMiddleware]
        Idem[IdempotencyMiddleware]
        Gzip[SmartGzipMiddleware]
        StaticCache[StaticCacheMiddleware]
        Cost[CostControlMiddleware]
    end

    subgraph Deps["Auth dependencies"]
        ReqUser[require_user]
        ReqAdmin[require_admin]
        ReqJob[require_admin_or_job]
        ReqPlatform[require_platform_admin / _or_job]
        Lockout[admin lockout helpers]
    end
```

### Module structure

```text
baselith/core/middleware/
├── __init__.py            # Public exports
├── observability.py       # RequestIdMiddleware
├── http_metrics.py        # HTTPMetricsMiddleware (pure ASGI, RED metrics; outermost)
├── security.py            # SecurityManager, auth dependencies
│                          #   (re-exports RateLimiter + the two ASGI middlewares)
├── rate_limiter.py        # RateLimiter (Redis Lua sliding-window + fallback)
├── _admin_lockout.py      # AdminLockoutMixin (admin Basic-auth lockout state)
├── _admin_credentials.py  # Argon2id / PBKDF2 admin-password check + verified-credential cache
├── _admin_throttle.py     # AdminGlobalThrottle: the global failure ceiling + known operator sources
├── platform_guard.py      # platform_admin / platform_admin_or_job: role gate, then the platform tenant
├── _security_env.py       # Environment helpers for the security middleware
├── security_headers.py    # RequestSizeLimitMiddleware, SecurityHeadersMiddleware
├── _security_metrics.py   # SECURITY_EVENTS Prometheus counter (shared)
├── _audit_budget.py       # AuditBudget: per-source cap and per-outcome ceiling on the audit rows a 401/403 may write
├── _quiet_log.py          # warn_at_most_once_a_minute: a warning that may repeat once a minute
├── _reserved_tenant.py    # the reserved-tenant refusal enforce_auth delegates to
├── cost_control.py        # CostControlMiddleware, CostController, cost_controller
├── optimization.py        # StaticCacheMiddleware, SmartGzipMiddleware
├── idempotency.py         # IdempotencyMiddleware (pure ASGI, Idempotency-Key replay)
├── _idempotency_store.py  # Redis replay-or-lock Lua step, lock keep-alive, pause while Redis is down, unverified `exp` reader (shared by the above)
├── _idempotency_replay.py # credential gate, request-body fingerprint, entry encode/decode, gzip-aware replay
├── csrf.py                # CSRFOriginMiddleware (pure ASGI, HTTP CSRF + WebSocket CSWSH)
├── plugin_activation.py   # PluginActivationMiddleware (pure ASGI)
├── plugin_context.py      # PluginContextMiddleware (pure ASGI)
├── api_deprecation.py     # APIDeprecationMiddleware (pure ASGI, RFC 9745 Deprecation + successor Link)
├── _plugin_route.py       # Per-request memo of the plugin route match (shared by the two above)
├── tenant.py              # TenantMiddleware
├── quota.py               # QuotaMiddleware
└── unhandled_error.py     # UnhandledErrorMiddleware (pure ASGI catch-all 500)
```

---

## Public API

```python
from baselith.core.middleware import (
    # Cost control
    CostController, CostControlMiddleware, CostStats,
    BudgetExceededError, cost_controller,
    # Security
    SecurityHeadersMiddleware, RequestSizeLimitMiddleware,
    RateLimiter, rate_limiter,
    require_user, require_admin, require_admin_or_job,
    require_scope, enforce_scoped_capability,
    verify_admin_password, verify_admin_password_async, check_admin_lockout,
    record_admin_failure, clear_admin_failures,
    # CSRF / idempotency
    CSRFOriginMiddleware, IdempotencyMiddleware,
    # Plugin activation + plugin context (request → owning plugin)
    PluginActivationMiddleware, PluginContextMiddleware,
    # Tenant
    TenantMiddleware,
    # Quotas
    QuotaMiddleware,
    # HTTP RED metrics
    HTTPMetricsMiddleware,
    # Catch-all 500 inside the observability layers
    UnhandledErrorMiddleware,
)
```

`RequestIdMiddleware` is imported from `baselith.core.middleware.observability`;
`APIDeprecationMiddleware` from `baselith.core.middleware.api_deprecation`;
`StaticCacheMiddleware` and `SmartGzipMiddleware` from
`baselith.core.middleware.optimization`.

---

## Middleware stack & wiring

The stack is assembled in `baselith/core/api/factory.py`. Starlette executes middleware
**last-added-first**, so the registration order below is roughly the reverse of
execution. The whole stack is now **pure ASGI** — the previous CSRF and
plugin-activation `BaseHTTPMiddleware` closures were replaced by dedicated ASGI
middlewares (`CSRFOriginMiddleware`, `PluginActivationMiddleware`). The factory
adds, in order:

| Added in factory | Class | Purpose |
| ---------------- | ----- | ------- |
| `CostControlMiddleware` | `cost_control.py` | Per-request token/query budget tracking |
| `StaticCacheMiddleware` | `optimization.py` | `Cache-Control` for `/static` and `/console` (header pre-encoded once at construction) |
| `SmartGzipMiddleware` | `optimization.py` | Gzip compression, skipping `/chat/stream` and `/v1/chat/stream` |
| `IdempotencyMiddleware` | `idempotency.py` | Replay the stored response for a repeated `Idempotency-Key` on a mutating request — added before Tenant/CORS so it runs *inside* them (tenant context already set) |
| `PluginActivationMiddleware` | `plugin_activation.py` | Lazily activate plugins on first matching request; a plugin whose activation failed is answered `503` + `Retry-After` for 60 s without a new attempt (an RFC 9457 problem document, `code: "plugin_unavailable"`). A plugin an operator disabled is not activated; its [routes answer `503` themselves](plugins.md#what-a-disabled-plugin-answers) |
| `TenantMiddleware` | `tenant.py` | Derive tenant context from the auth user |
| `PluginContextMiddleware` | `plugin_context.py` | Attribute each request to its owning plugin (LLM policy seam) |
| `QuotaMiddleware` | `quota.py` | Enforce per-identity + per-tenant usage quotas (`429` when exhausted) |
| Plugin app-level middleware | `baselith/core/plugins/app_setup.py` | Whatever installed plugins add by overriding `Plugin.setup_app_middleware` (`apply_plugin_app_middleware`; best-effort — a failing plugin never blocks boot). Only plugins the enable-list in `configs/plugins.yaml` allows are consulted — the same rule the lifespan applies to routers, read through `baselith/core/plugins/config_file.py`, so a plugin disabled there installs no middleware and mounts no SPA either |
| `CSRFOriginMiddleware` | `csrf.py` | Validate `Origin` on state-changing requests **and on every WebSocket handshake** — a single cheap header compare that rejects before a quota unit is consumed, an idempotency lock taken or a plugin route matched |
| `TrustedHostMiddleware` | Starlette | Host header validation — mounted **only** when `TRUSTED_HOSTS` is non-empty (default `[]`); added after CSRF so it runs outermost of the two; see the note below |
| `RequestSizeLimitMiddleware` | `security_headers.py` | Reject oversized bodies before any inner middleware (auth, quotas, gzip) does work; inner only to the catch-all, CORS and the observability layers, none of which reads the body |
| `UnhandledErrorMiddleware` | `unhandled_error.py` | Catch-all `500`: renders an unhandled exception as RFC 9457 `problem+json` *inside* CORS, `SecurityHeaders` and `RequestId`, then re-raises — see [below](#unhandlederrormiddleware) |
| `CORSMiddleware` | FastAPI | CORS, outer to every perimeter guard so a browser can read their refusals (credentials disabled for wildcard origins; preflight answers cacheable for `max_age=7200`, the ceiling Chromium honours, instead of Starlette's 600s — see below) |
| `SecurityHeadersMiddleware` | `security_headers.py` | Inject baseline security headers / CSP — registered near-outermost so they land on **every** response, including short-circuits from the inner guards |
| `APIDeprecationMiddleware` | `api_deprecation.py` | Add `Deprecation: @<date>` (RFC 9745) and `Link: </v1/…>; rel="successor-version"` to responses of the deprecated unprefixed API paths — see [below](#apideprecationmiddleware) |
| `RequestIdMiddleware` | `observability.py` | Propagate / generate `X-Request-ID` so every response (incl. short-circuited errors) carries it and every inner log line can bind it |
| `HTTPMetricsMiddleware` | `http_metrics.py` | Registered **last** → **outermost**: RED metrics measuring true end-to-end latency and capturing every response status |

!!! note "Outermost ordering"
    `HTTPMetricsMiddleware` is registered **last**, making it the **outermost**
    layer: it times every request end to end and records every status,
    including error responses short-circuited by inner middleware.
    `RequestIdMiddleware` sits just inside it, so every response carries an
    `X-Request-ID`; `SecurityHeadersMiddleware` just inside that, so
    CSP/HSTS/nosniff also land on responses emitted by the inner guards
    (TrustedHost `400`s, CSRF `403`s, `413`s, CORS preflights); CORS just
    inside that, so every guard's refusal carries the CORS grant; then
    `UnhandledErrorMiddleware`, so an unhandled exception still leaves through
    all four; and `RequestSizeLimitMiddleware` just inside that, so oversized
    bodies are rejected before any other middleware does work. Neither of the
    two outermost layers ever short-circuits a request.
    `tests/unit/core/api/test_middleware_order.py` pins the sequence.

!!! warning "`TRUSTED_HOSTS` is empty by default"
    Because the factory only calls `app.add_middleware(TrustedHostMiddleware, ...)`
    when `TRUSTED_HOSTS` is non-empty, the default stack validates **no** `Host`
    header: a spoofed `Host` / `X-Forwarded-Host` poisons absolute URLs built
    from the request and host-keyed caches. `baselith.core.api.startup_checks` therefore
    **refuses to boot** in production when this happens (the hostnames are
    deployment knowledge the framework cannot infer, so it asks for them
    instead of guessing); `BASELITH_ALLOW_UNVALIDATED_HOST=true` is the
    explicit, auditable opt-out that downgrades the refusal to an ERROR log. See
    [Host header validation](../advanced/security.md#host-header-validation).

---

## RequestIdMiddleware

`baselith/core/middleware/observability.py`. Reads an incoming `X-Request-ID` header (or
generates a UUID), sets the `request_id` contextvar, binds it to the structured
logging context, and echoes it back on the response.

It also joins the request id to the trace, so either id leads to the other:

- the id is set as the **`baselith.request_id`** attribute of the server span
  (when a span is recording), so a tracing backend finds the trace from the id
  a caller quotes in a bug report;
- a traced request is answered with a **`traceresponse`** header (W3C Trace
  Context Level 2): `00-<trace-id>-<span-id>-<flags>`, flags `01` sampled or
  `00` not. A client — a browser app, an SDK, `curl -i` — can name the trace
  of the call it just made. CORS exposes the header. A `traceresponse` or
  `X-Request-ID` set by an inner layer is replaced, never duplicated. Without
  a valid span the header is absent.

The same trace id lands in every log line of the request (see
[Observability › Log ↔ trace correlation](observability-module.md)) and in
the `trace_id` member of an error document
([Error Envelope](../api/rest.md#error-envelope)).

An incoming id is honoured only when it is a bounded ASCII token —
`[A-Za-z0-9._-]{1,128}` (UUIDs, ULIDs, trace ids, short opaque tokens all
fit). Anything else — CR/LF, whitespace, `;`, non-ASCII, an 8 KiB blob — is
replaced by a fresh UUID4. The value is echoed on the response, bound into
every log line for the request and copied into the RFC 9457 `request_id`
member, so an unvalidated header would be a log-/header-injection primitive
and an unbounded per-request allocation. The request path bound into the same
log context (`http_path`) is caller-controlled too, so it is sanitised to a
single line and truncated to **256** characters.

The bundled nginx gateway (`deploy/nginx/nginx.conf`) applies the **same
rule at the edge**: a caller id matching that pattern is kept, anything else
is replaced by nginx's own `$request_id` (32 hex characters), and the result
is both sent upstream as `X-Request-ID` and written to the access log. The
edge line and every application log line for a request therefore carry one
id; before, a request the app had to re-id (or one that arrived without an
id) had an edge log entry nothing in the app log could be matched to.

---

## HTTPMetricsMiddleware

`baselith/core/middleware/http_metrics.py`. The outermost layer; emits the RED
(Rate / Errors / Duration) signals for the HTTP server to the Prometheus
registry scraped at `/metrics`: `http_requests_total{method, route, status}`,
`http_request_duration_seconds{method, route}` and
`http_requests_in_progress{method, route}`. The `route` label is the matched
path *template* (e.g. `/api/plugins/{plugin_name}`) read from the scope the
router mutates in place — never the raw URL — so per-id paths collapse into one
series, and everything below a mount is one `/<mount>/{path}`; unmatched requests
bucket under `__unmatched__` and unusual verbs under
`OTHER`, keeping the label set bounded regardless of traffic. See
[HTTP RED metrics](../advanced/observability.md#http-red-metrics-automatic).

---

## UnhandledErrorMiddleware

`baselith/core/middleware/unhandled_error.py`. Pure ASGI. Starlette renders an
unhandled exception in `ServerErrorMiddleware`, the outermost layer of all —
outside `RequestIdMiddleware`, `SecurityHeadersMiddleware` and CORS. A `500`
built there had no `X-Request-ID` header, a `null` `request_id` in the problem
body (the contextvar was already reset), no CSP/`nosniff`, and no
`Access-Control-Allow-Origin`, so a browser client saw an opaque CORS failure
instead of the error, and the one correlation id an operator needs was missing.

This layer sits inside those three and renders the same RFC 9457 document
through `baselith.core.api.errors.unhandled_exception_handler`, so a `500` carries the
`X-Request-ID` header, the `request_id` member, the security headers and the
CORS grant like every other response. The exception is then **re-raised**:
`ServerErrorMiddleware` sees that a response has started, skips its own
rendering and propagates it to the server as before, so nothing is swallowed.
`ServerErrorMiddleware` still calls the same handler (and discards its
response); the handler marks the exception on its first pass, so one failure
is **one** `Unhandled exception` ERROR line, not two. A failure *after* the response has
started cannot be answered and is propagated untouched. WebSocket and lifespan
scopes pass straight through.

---

## RequestSizeLimitMiddleware

`baselith/core/middleware/security_headers.py` (re-exported from `baselith.core.middleware.security`).
Enforces a maximum request body size in two
stages: a cheap `Content-Length` reject, then a streaming byte counter on the
receive channel (defends against chunked-encoding bypass and missing
`Content-Length`). Oversized requests get `413 Request Entity Too Large`.

The streaming stage is a **hard cut**, not a post-hoc check: the chunk that
crosses the cap is never handed to the application — the receive channel
raises instead, so `request.body()` cannot materialise the rest of an
oversized body before the `413` is written. The exception propagates back to
this middleware (it sits outside the router and `ExceptionMiddleware`), which
answers the `413` itself; a handler that swallows it and answers anyway still
has its response replaced — or, if it had already started responding before
the overflow, cut short (no further frames are forwarded, so the server closes
the incomplete response). Both rejection paths add `Connection: close`, so the
server drops the connection instead of draining the unread remainder to keep
it alive.

- Configured via `SecurityConfig.max_request_size_bytes` (factory default
  10 MiB); `0` disables it.
- WebSocket and lifespan scopes pass through unchanged (a handshake has no
  `http.request` body to meter; its cross-origin guard is
  [`CSRFOriginMiddleware`](#csrforiginmiddleware)).

### Per-route caps

A streaming-upload route legitimately accepts bodies the JSON default must
keep refusing — a 50 MiB document intake against a 10 MiB memory-exhaustion
guard. That cap is a property of the route, not of the deployment, so raising
`MAX_REQUEST_SIZE_BYTES` (which would lift the guard for *every* endpoint) is
the wrong lever. The route's owner registers its own instead:

```python
from baselith.core.middleware.security import register_request_size_override

# A plugin declares this when it mounts, for its own path prefix.
register_request_size_override("/myplugin/api/uploads/", 51 * 1024 * 1024)
```

- Longest matching prefix wins; everything else keeps the configured default.
- `0` disables the check under that prefix; a relative prefix or a negative
  size raises `ValueError`.
- Overrides are resolved **per request**, so registering after the app has
  been built still takes effect (plugins mount later than the middleware
  stack). `clear_request_size_overrides()` drops them again — for tests, or a
  plugin reload.
- The route still enforces its own limit while streaming to disk: the
  override widens the host guard, it does not replace the route's.

---

## SecurityHeadersMiddleware

`baselith/core/middleware/security_headers.py` (re-exported from `baselith.core.middleware.security`).
Injects baseline headers in the `send` wrapper so
streaming responses are unaffected. Always sets `X-Content-Type-Options`,
`X-Frame-Options`, `Referrer-Policy`, and `X-XSS-Protection`. When
`security_headers_enabled` is on it adds a strict default Content-Security-Policy
(overridable via config), an optional `Permissions-Policy`, the cross-origin
isolation pair `Cross-Origin-Opener-Policy` (default
`same-origin-allow-popups`, so OAuth/SSO popups opened *by* the console keep
working) and `Cross-Origin-Resource-Policy` (default `same-origin`; use
`same-site` for split api/app subdomains that embed assets from this host —
CORS-approved `fetch` calls from `ALLOW_ORIGINS` are exempt by design), and
HSTS when `enable_hsts` is set. Either cross-origin header is omitted when its
config value is empty. The header list is pre-encoded once per process.

Responses to **credentialed** requests (an `Authorization` or `X-API-Key`
header present) additionally get `Cache-Control: no-store` unless the route
set its own directive (OWASP REST Security: an authenticated response is for
that caller only and must not land in a browser, proxy or CDN cache).
Anonymous responses are untouched, so static assets and the SPA entry point
keep the caching that `StaticCacheMiddleware` / `SPAStaticFiles` chose.

The strict default CSP is `script-src 'self'` with
`img-src 'self' data: blob: https:` — `blob:` so a bundled SPA can render an
image it fetched over the API through `URL.createObjectURL` — plus
`base-uri 'self'`, `form-action 'self'` and `object-src 'none'`: all three
default to permissive when omitted, so the policy states them to close the
`<base>`-rebasing, form-hijacking and legacy plugin-embedding vectors.
`script-src 'self'`
blocks the FastAPI
interactive docs (Swagger UI / ReDoc) — they load their bundles from the
jsDelivr CDN and bootstrap with an inline `<script>`. The middleware therefore
emits a **path-scoped relaxed CSP** for the `/docs` and `/redoc` routes only
(whitelisting `https://cdn.jsdelivr.net` and `'unsafe-inline'`); every other
route keeps the strict policy. An explicit operator `content_security_policy`
always wins and is applied verbatim to all routes, docs included. Both the
strict and docs header lists are cached independently after first use.

---

## CSRFOriginMiddleware

`baselith/core/middleware/csrf.py`. One allowlist (`ALLOW_ORIGINS`) and one decision
function guard two different attacks.

**HTTP (CSRF).** Only `POST`/`PUT`/`PATCH`/`DELETE` are checked. An `Origin`
that is present, not allowlisted and not same-origin ⇒ `403`, an RFC 9457
problem document with `code: "csrf_origin_rejected"` (and the request's
`request_id`). The `*` wildcard
accepts any explicit `Origin`. **Same-origin** requests always pass without an
allowlist entry — `Sec-Fetch-Site: same-origin`, or an `Origin` whose scheme,
host and port equal the request's own (ASGI scheme + `Host`; `ws`/`wss` map to
`http`/`https`). A page the deployment serves itself (the `/admin` dashboard)
cannot be a cross-site forgery. `same-site` with a foreign `Origin` is **not**
admitted: it also covers sibling subdomains the operator may not control.

**WebSocket (CSWSH).** The Same-Origin Policy does not apply to WebSockets, so a
handshake from any page on the internet would otherwise come up authenticated
with the victim's ambient cookies / Basic-Auth. **Every** handshake is checked —
a socket is bidirectional from the first frame, so there is no "safe method"
exemption. The middleware runs on `websocket` scopes and applies the same
decision function before the handshake reaches the route.

**`Sec-Fetch-Site` fallback (both transports).** A request with no `Origin` but
`Sec-Fetch-Site: cross-site` is rejected **even in wildcard mode**: the header is
UA-set and unforgeable from script, so it is positive proof a browser initiated
the request from another site. Requests with *neither* header keep passing —
that combination is impossible for a browser and identifies `curl`, server-to-
server SDKs and native WebSocket clients. Without an `Origin`, `same-origin`,
`same-site` and `none` also pass.

**How a WebSocket denial is emitted.** A bare `return` would leave the peer
hanging until timeout, so the middleware consumes the initial
`websocket.connect` and then answers:

| Server capability | Denial | Client sees |
| --- | --- | --- |
| `websocket.http.response` in `scope["extensions"]` (uvicorn `websockets`/`wsproto`, Starlette `TestClient`) | `websocket.http.response.start` + `.body` | Real `HTTP 403` + JSON body |
| Extension absent | `websocket.close` before `websocket.accept`, code `1008` | Failed handshake (uvicorn answers `403`) |

Rejections increment `security_events_total` with
`reason="csrf_origin_rejected"` / `reason="cswsh_handshake_rejected"`, and both
log the offending origin plus the configured allowlist — the fix for the classic
reverse-proxy 403 is then obvious (add the public origin to `ALLOW_ORIGINS`).
The logged `Origin` is attacker-supplied and logged before any authentication,
so it is sanitised to one line and truncated to **256** characters.

!!! note "Same-origin browser UIs need no allowlist entry"
    Browsers send `Origin` on same-origin WebSocket handshakes too; a UI served
    by the deployment itself (e.g. a plugin dashboard opening a
    WebSocket) passes because that `Origin` equals the handshake's own origin.
    Behind a TLS-terminating proxy that does not forward the scheme the server
    sees `http`/`ws` while the page is `https` — list the public origin in
    `ALLOW_ORIGINS` in that case.

See [WebSocket Origin validation](../advanced/security.md#websocket-origin-validation-cswsh).

---

## CostControlMiddleware

`baselith/core/middleware/cost_control.py`. Initializes a per-request `CostStats`
(contextvar-isolated) so application code can call the shared `cost_controller`
to track token usage and graph queries.

```python
from baselith.core.middleware import cost_controller

cost_controller.track_tokens(120, model="claude-sonnet-4-6")
cost_controller.track_query("MATCH (n) RETURN n LIMIT 10")
stats = cost_controller.get_stats()
```

`CostController` raises `BudgetExceededError` when a budget is exceeded
(tokens, `graph_query_limit`, `graph_max_hops`).

Tokens have **one** cap, `ORCHESTRATOR_LOOP_MAX_TOKENS` (400,000), and the run's
`LoopBudget` enforces it. While a run counts a call, the controller only keeps the
total for the cost report (the `budgeted=True` argument of `track_tokens`). A model call
made outside any run, from a route that asks the model directly, is held to the same
cap here. `AGENT_MAX_TOKENS` is a second cap enforced next to it, so the lower of the two
stops the run. It is unset by default, deprecated since 1.10 and removed in 2.0.

The middleware
catches it and, if the response has not started, returns `429` as an RFC 9457
problem document (`code: "budget_exceeded"`, `title: "Quota exceeded"`, a
fixed `detail` that never names the configured thresholds, the request's
`request_id`, and `Retry-After` when the exception carries a `retry_after`
hint). The `budget_exceeded_handler` in `baselith/core/api/errors.py` answers a breach
raised deep inside a route with the same document. Limits are sourced from app/storage config; the global
`cost_controller` instance is constructed at import time.

That `429` comes *after* the handler has spent its budget, so before answering
the middleware sets the ASGI scope key `baselith.work_done`
(`WORK_DONE_SCOPE_KEY`). The outer `QuotaMiddleware` reads it and does **not**
refund the quota unit, although `429` is otherwise a refunded status.

The middleware opens the context for **HTTP scopes only**. Without a context
`track_tokens`, `track_query` and `track_sql_query` are silent no-ops and no
ceiling applies, so the chat WebSocket (whose scope the middleware passes
through) calls `cost_controller.initialize()` itself at the start of every turn;
a breach there is answered with an `error` frame carrying the same fixed
`BUDGET_EXCEEDED_DETAIL` text as the `429`. A queued job runs under no
per-request context either: see [Task Queue](task-queue.md).

---

## APIDeprecationMiddleware

`baselith/core/middleware/api_deprecation.py`. Every API router is mounted under `/v1`
and, for backward compatibility, at its unprefixed path
(`baselith/core/api/versioning.py`: `versioned_routers` / `legacy_include_kwargs`). The
unprefixed copy is included with `deprecated=True` (OpenAPI) **and** a marker
dependency, `mark_deprecated_path`, that sets the scope key
`baselith.deprecated_api_path`. At `http.response.start` this middleware reads
that key and adds:

```http
Deprecation: @1791072000
Link: </v1/chat>; rel="successor-version"
```

A dependency, not the matched route's `deprecated` attribute: FastAPI keeps an
include-level `deprecated=True` on a private per-include context, so the route
object a middleware sees says `None`. Because the marker runs with the route's
dependencies, every outcome of a deprecated route — success, `HTTPException`,
validation error, streaming — carries the headers; a request that never
reached one (a `404`, an outer guard's refusal, any `/v1/...` path) does not.
With `API_V1_ENABLED=false` nothing is versioned and nothing is marked.

The OpenAPI `operationId` follows the same split. `generate_operation_id` (same
module, passed to `FastAPI(generate_unique_id_function=...)` in `create_app`)
names a `/v1` operation `{tag}_{handler}` — `webhooks_create_webhook` — and
leaves every other operation, the deprecated unprefixed copy included, with the
id FastAPI derives from the path, so the two copies never share an id. See
[REST › API Versioning](../api/rest.md#api-versioning).

---

## StaticCacheMiddleware & SmartGzipMiddleware

`baselith/core/middleware/optimization.py`.

- **`StaticCacheMiddleware`** adds `Cache-Control: public, max-age=<n>` to
  `/static` and `/console` responses, but forces `no-store` for `application/json`
  console responses so the SPA shell stays fresh.
- **`SmartGzipMiddleware`** subclasses Starlette's `GZipMiddleware` (level **3**,
  from 6: about a third of the CPU for ~3% more bytes on JSON; bodies under
  **1000** bytes, from 500, are left alone) but skips
  compression entirely for configured `excluded_paths` (the factory excludes
  both `/chat/stream` and `/v1/chat/stream`) to preserve the streaming
  "typewriter" effect. Requests whose `Accept` names `text/event-stream` are
  bypassed too. Every other streamed response is caught from the *response*
  side: a streaming media type (`text/event-stream`, `application/x-ndjson`,
  `application/stream+json`, `application/jsonl`, `application/x-jsonlines`)
  or an `X-Accel-Buffering: no` header on `http.response.start` flips the
  responder into raw pass-through for the rest of that response, so a
  `fetch`-based NDJSON reader (which sends `Accept-Encoding: gzip` and no
  event-stream `Accept`) still gets each frame the moment it is written.

    That decision lives in an ASGI `send` wrapper installed by the responder's
    `__call__`, on purpose not in an override of the parent's compression
    hook: Starlette renamed that hook (`send_with_gzip` up to 0.38,
    `send_with_compression` from 1.x) and an override keyed on one name
    matches nothing on the other, silently. Through the stock compressor a
    28-byte heartbeat frame leaves as a **0-byte** body write — every one of
    them, until the response ends — and a reverse proxy with a read timeout
    cuts a minutes-long stream while the worker is still busy. Non-streaming
    responses are forwarded to whichever hook the installed Starlette
    provides. `tests/unit/core/optimization/test_gzip_sse.py` runs the
    streaming cases under both hook names.

---

## IdempotencyMiddleware

`baselith/core/middleware/idempotency.py`. Pure ASGI, **enabled by default** (the factory
always mounts it; `BASELITH_IDEMPOTENCY_ENABLED=false` turns it off). A mutating
request (`POST`/`PUT`/`PATCH`/`DELETE`) carrying an `Idempotency-Key` header has
its response captured in Redis; a later request with the same key replays it
with an `Idempotency-Replayed: true` header instead of re-executing the side
effect. Streaming (`text/event-stream`) and oversized responses pass through
uncached; nothing is stored unless the request **matched a route**; `5xx`,
`404`/`405` and retryable `4xx` (`401`/`403`/`408`/`425`/`429`) are never
stored; a duplicate still in flight gets `409`; a retry reusing the key with a
**different request body or query string** gets `422`; and the whole thing is fail-open if
Redis is down. Every refusal is an RFC 9457 problem document with a stable
`code` — `idempotency_key_invalid` (`400`, key over the length cap),
`idempotency_key_in_flight` (`409`), `idempotency_key_mismatch` (`422`) — and
the request's `request_id`.

**Tee, not buffer.** Capture never delays the response: **every** response is
forwarded frame by frame as the app produces it — the start frame and all
non-final body chunks go out immediately, so time-to-first-byte never waits
for the full body to be generated (the middleware used to buffer the whole
response before sending anything). A cacheable response is *additionally*
accumulated on the side, and only its **final** chunk waits for the single
Redis store round-trip: persisting before that last emit guarantees that a
client which saw the complete response gets a replay on its next retry.
SSE, oversized and non-cacheable (unrouted, `5xx`, `404`/`405`,
retryable-`4xx`) responses are never accumulated at all.

**Bound to the payload.** The request body is hashed (SHA-256) *as the app
reads it* — a `receive` wrapper feeding one streaming hash, so the body is
never held twice — and the digest is stored with the response. On the replay
path the app does not run, so the retry's body is drained through the same
hash and compared: a mismatch is refused with `422` (the behaviour
`draft-ietf-httpapi-idempotency-key-header` specifies) instead of handing the
first payload's response to a different request. A handler that never reads
its body stores no digest (its result cannot depend on it), and entries written
before fingerprinting replay as before.

**The lock outlives long handlers.** The in-flight lock's TTL is capped at
300 s so a crashed worker cannot block a key for long; while the handler runs
a background task re-arms it every third of that (`EXPIRE`, a no-op once the
lock is released), so a handler slower than the cap no longer loses its lock
to a concurrent duplicate.

**The lock is released whenever nothing was stored.** Unless the response was
persisted (which drops the lock in the same pipeline), the lock is released:
a streamed, oversized, `5xx` or retryable-`4xx` response, a handler that never
answered, and a Redis store write that failed. A cancelled request — a client
disconnect or a worker shutdown, which arrives as `CancelledError` — releases
it as well. Before, both a cancellation and a failed store left the lock held
for up to the 300 s cap, at exactly the moment the client retried, so the
retry got `409`.

**Replay honours `Accept-Encoding`.** Compression (`SmartGzipMiddleware`) runs
*inside* this layer, so a stored body may be gzip-encoded. A retry that does
not accept gzip gets it decompressed, with `Content-Encoding` dropped and
`Content-Length` recomputed, instead of bytes it cannot read.

**One round trip before the route runs.** "Is there a stored response?" and
"claim the in-flight lock" are a single atomic Lua step
(`baselith/core/middleware/_idempotency_store.py`, registered once per process like
the rate limiter's script): the script returns the stored payload, or takes
the lock with `SET NX EX`, or reports the lock held. They used to be a `GET`
followed by a `SET NX` — two Redis latencies on the hot path of every keyed
mutating request — plus a third `GET` whenever the lock was held, to cover
the gap between the two in which a concurrent duplicate could have finished.
Inside one script there is no gap, so the `409` needs no re-check either. A
client without `register_script` (a minimal stand-in) keeps the sequential
path, re-check included.

**A dead Redis does not slow every keyed request.** The layer is fail-open, but
finding out that Redis is gone takes the connect timeout (two seconds), and every
keyed request used to pay it. After **three failures in a row** Redis is not asked
for three seconds: requests in that window run at once, unprotected as they would
have been anyway. Then one is tried again, and a success closes the matter. A single
dropped connection changes nothing, because skipping this layer can let a
duplicate through. The outage is logged at most once a minute.

**Who a stored response belongs to.** Replay happens *before* route
authentication, so the storage key is `{tenant}:{identity}:{method}:
{sha256(path)}:{sha256(key)}` where `identity` is a hash of the raw
`Authorization`/`X-API-Key` header — and that header must **verify**: the
middleware reads the per-request auth memo the tenant layer already filled
(`baselith/core/middleware/_auth_memo.py`, no extra verification), and a credential
that does not authenticate (junk, expired, an unsupported scheme such as
`Basic`) gets no bucket at all — the request runs, nothing is stored. Before
this, every distinct header value minted its own bucket, so an
unauthenticated client could fill Redis. The path is hashed rather than
embedded so the caller cannot choose Redis key material. A caller presenting **no** credential is
given no idempotency at all — the request runs, nothing is stored, nothing is
replayed — because all such callers would otherwise share one bucket, leaving
the (non-secret) `Idempotency-Key` as the only thing between one anonymous
caller and another's cached response. Set
`BASELITH_IDEMPOTENCY_ALLOW_ANONYMOUS=true` to opt back in with per-peer-address
bucketing (weak: NAT and reverse proxies collapse callers onto one address);
anonymous entries follow the same routed-only, never-`404`/`405` rule.

Knobs and the full rationale: [Idempotency-Key replay](../advanced/runtime-tuning.md#idempotency-key-replay).

---

## TenantMiddleware

`baselith/core/middleware/tenant.py`. Reads the authenticated `AuthUser` from
`scope["state"].user` (or `scope["user"]`), derives the `tenant_id` (defaulting
to `"default"`), binds it to the tenant contextvar and to structlog, and resets
it on exit. It also binds the authenticated `user_id` (when present) via
`set_user_context`, so plugins declaring `tenancy: personal` can resolve a
per-user tenant — see [Per-plugin tenancy](../advanced/multi-tenancy.md#per-plugin-tenancy-personal-vs-shared).
WebSocket and lifespan scopes are skipped.

---

## PluginContextMiddleware

Pure-ASGI middleware that resolves each HTTP request's path to the plugin that
owns it (router prefix via the plugin registry, then mounted sub-app prefix)
and binds that identity to `baselith.core.context.set_plugin_context` for the request's
duration. Downstream framework seams — notably the central per-plugin LLM
policy consulted by `get_llm_service()` — read it back via
`baselith.core.context.get_current_plugin()`. Attribution is path-derived, never a
client header, and strictly best-effort: an unresolvable path passes through
unattributed. See [Services — Central Per-Plugin LLM
Policy](services.md#central-per-plugin-llm-policy).

## QuotaMiddleware

`baselith/core/middleware/quota.py`. Self-authenticates from the caller's credentials,
then consumes one unit from both the caller's **identity** budget and their
**tenant** aggregate budget via `QuotaManager`. If either calendar window (daily /
monthly) is exhausted it short-circuits with `429` before the route runs. Its
`Retry-After` is the number of seconds until the exhausted window rolls over
(midnight UTC for the daily window, the first of next month for the monthly
one): nothing frees up earlier, and the old flat `60` told a daily caller to
retry 1 440 times for nothing. A quota store that cannot answer (Redis down)
is a `503` with `Retry-After: 5` and a `Quota service unavailable` body —
fail closed, but as a stamped response instead of an exception escaping the
stack. A complete no-op unless `QUOTAS_ENABLED`; unauthenticated requests are
not quota-scoped and pass through. See [Usage Quotas](quotas.md) for the budget
model and configuration.

**A user's cancel is never metered.** `POST /agent/runs/{run_id}/cancel` passes
through without a check or a unit: it ends spending, and refusing it to whoever has
no units left would leave the run that used them up going. The rate limiter still
applies. A message to a run (`POST /agent/runs/{run_id}/messages`) is metered: it asks
for more work. Its `404` and `409` refusals are refunded like any other.

**Refund when no work was done.** The unit is taken *before* the route runs
(the check must precede the work), then given back via
`QuotaManager.refund_pair` when the response status shows nothing was done:
`401`, `403`, `404`, `405`, `409` (the idempotency layer's "duplicate still in
flight"), `429` (an inner guard such as the rate limiter) and `503` (e.g. a
plugin that failed to activate) — `REFUNDED_STATUSES` — and any response
carrying `Idempotency-Replayed` (a stored response, nothing re-executed). The
status is read from the `http.response.start` frame, so streaming responses
are handled without buffering; the refund uses the same timestamp as the
consumption, so it hits the same period keys even across midnight. Other
statuses — including `400`, `422` and `5xx` other than `503` — keep the unit,
since the handler may have done (and billed) work. So does a request whose
scope carries `baselith.work_done`: `CostControlMiddleware` sets it on its
post-work `429`. A failed refund is logged and leaves the unit spent; how the
store gives a unit back is described in
[Usage Quotas](quotas.md#refunds).

**Turns that are not HTTP requests.** The middleware passes non-HTTP scopes
through, so a long-lived connection takes its units through two helpers in the
same module instead: `consume_quota_turn(user)` (the same atomic
`check_and_consume_pair` on the identity-and-tenant pair; returns a `QuotaTicket`,
`None` when quotas are off or the caller is anonymous; raises `QuotaExceededError`
when a window is full and `QuotaUnavailableError` when the store cannot answer,
consuming nothing in either case) and `refund_quota_turn(ticket)` (the same
`refund_pair`, with the consumption's timestamp, best-effort). The chat
WebSocket calls them once per turn and gives the unit back only when the turn did
no work, the analogue of the refunded statuses above; see
[REST API › WebSocket Chat](../api/rest.md#websocket-chat-ws-v1chatws).

Infrastructure paths are **exempt from quota metering**: `/health`,
`/health/ready`, `/docs`, `/redoc`, `/openapi.json` and `/metrics` — plus their
`/v1/health`, `/v1/health/ready` and `/v1/metrics` aliases — pass straight
through. Without the allowlist a full JWT/API-key verification ran on every
liveness poll and Prometheus scrape.

!!! note "API-key callers are quota-scoped too"
    Credentials are read from `Authorization` first; when it is absent but an
    `X-API-Key` header is present, the middleware synthesizes `ApiKey <key>`
    (mirroring what the route auth dependency does) and authenticates that. A
    caller authenticating purely by API key is therefore metered like any bearer
    caller — without this, API-key traffic would slip past `QUOTAS_ENABLED`
    entirely. The verified user is memoized on `scope["state"]` so the route's
    own auth dependency does not re-verify the same token.

`QuotaMiddleware` and `TenantMiddleware` both resolve that credential through
the shared helper in `baselith/core/middleware/_auth_memo.py`: `effective_auth_header()`
builds the same `Authorization`/`ApiKey <key>` value the route dependency would
see (so the two middlewares and the dependency memo-match on an identical
string), and `auth_manager()` resolves the app-configured `AuthManager` with a
core-global fallback — probing the service registry with `has()` first, since
the manager is normally unregistered and a raised-and-caught
`ServiceNotFoundError` used to cost every request twice. Only `Bearer` and
`ApiKey` credentials are verified there: `Basic` (the `/admin` and `/metrics`
routes verify it themselves) resolves to "no user" without calling
`AuthManager.authenticate`, which used to refuse it with an
"unsupported scheme" `WARNING` on every call. `effective_auth_header()` coerces its return to an
explicit `str` rather than passing through `Headers.get()`'s untyped result.

---

## Authentication & authorization

`baselith/core/middleware/security.py` also houses the auth layer. `SecurityManager`
(singleton via `get_security_manager()`) performs authentication, role checks,
and rate limiting; the FastAPI route dependencies are thin wrappers over it.

### Dependencies

```python
from baselith.core.middleware import require_user, require_admin, require_admin_or_job
from fastapi import Depends

@router.post("/chat", dependencies=[Depends(require_user)])
async def chat(...): ...
```

| Dependency | Allowed roles | Used by |
| ---------- | ------------- | ------- |
| `require_user` | `user`, `admin`, `job`, `scoped` | Chat, feedback ingestion |
| `require_admin` | `admin` | Status, feedback listing, plugin management |
| `require_admin_or_job` | `admin`, `job` | Tenant-scoped automation routes |
| `require_platform_admin` / `platform_admin(what)` | `admin` of the platform tenant | Plugin management and updates, `/status` |
| `require_platform_admin_or_job` / `platform_admin_or_job(what)` | `admin`, `job` of the platform tenant | Indexing, Backstage exporters |

Each enforces authentication (via `X-API-Key` or `Authorization: Bearer`),
intersects the caller's roles with the allowed set (raising `401`/`403`), and
applies a per-role rate limit before returning the resolved role string. The
authenticated `AuthUser` is attached to `request.state.user`; the tenant context
is set to the user's tenant and the user context to the user's id (both
identity-derived, never from a request header); `TenantMiddleware` binds them for
every authenticated request and releases them with the request. The user's
[agent principal](auth.md#the-agent-principal) (the client of an agent delegation
and the scopes it was granted) is bound beside them, so the code below the gate
that decides by user id alone, a queued job and a tool call can tell a delegated
agent from its owner.

`scoped` identities (least-privilege API keys) are admitted only at the coarse
`require_user` gate so that capability-enforced routes (webhooks, compliance,
privacy — which call `enforce_scopes`) can adjudicate them by their explicit
scopes; the `SCOPED` role carries no role-derived scopes, so such a key is
authorized only where its own scopes cover the requirement. The control-plane
dependencies `require_admin` / `require_admin_or_job` deliberately omit
`scoped`.

### Platform-tenant dependencies

`require_admin` and `require_admin_or_job` check the **role** only: an admin
token bound to tenant `acme` passes them. That is right for a route that stays
inside the caller's tenant and wrong for one that acts on the whole deployment.
`baselith.core.middleware.platform_guard` adds the second question:

```python
from baselith.core.middleware.platform_guard import platform_admin, require_platform_admin_or_job

router = APIRouter(dependencies=[Depends(platform_admin("plugin management"))])

@router.post("/reindex", dependencies=[Depends(require_platform_admin_or_job)])
async def reindex(): ...
```

The dependency runs the role gate as a sub-dependency (so
`app.dependency_overrides[require_admin]` still governs the route, as in the
[test recipe](../advanced/testing.md)), then requires
`request.state.user.tenant_id` to equal the platform tenant
(`PLATFORM_TENANT_ID`, default `default`; the predicate is
`baselith.core.auth.platform.is_platform_user`). Another tenant's credential gets
`403 "<surface> spans every tenant; it is limited to platform-level credentials"`,
which names the surface and never a tenant, is counted
(`security_events_total{reason="platform_only"}`), logged and written to the
audit trail under the bounded `403` budget. `require_platform_user(user, what)` is the
synchronous form for a handler that already holds the principal (the compliance
and retention routes use it). When an application replaced the role gate through
`dependency_overrides` and bound no principal, the replacement is trusted; with
the framework's own gate a missing principal is refused. See
[Platform tenant](../advanced/security.md#platform-tenant).

Every `401` carries the same fixed detail (`"Authentication required."`) — the
rejection reason is written to the audit log (sanitized) and never to the
response, so the status cannot be used to enumerate which part of a credential
was wrong. See
[Error disclosure](auth.md#error-disclosure-the-401-body-says-nothing).

### Failed-auth throttle

The per-role limiter above only meters **already-authenticated** traffic: a
request whose credentials are rejected never reaches it. Without a second control
an attacker could stream unmetered `401`s at any `require_*` route and
brute-force credentials. `enforce_auth` therefore counts **failed** authentication
attempts per source IP on a dedicated key (`authfail:{ip}`) through the same
`RateLimiter`, using `SecurityConfig.auth_failure_limit_per_minute`
(`AUTH_FAILURE_LIMIT_PER_MINUTE`, default **20**) over the shared
`rate_limit_window_seconds` window. Once an IP exhausts the budget it receives
`429` (with `Retry-After`) instead of another `401`. Successful authentication
never touches the counter, so a mistyped token or a NAT'd client is not penalised;
set the value to `None` to disable the throttle (not recommended — it leaves
authenticated routes brute-forceable).

A failure is any *presented* credential that does not authenticate.
`AuthManager.authenticate()` reports an unknown bearer token or API key by
returning the anonymous identity rather than raising, so the throttle is
charged on that path too (before the audit write); a request with no
credential is not charged. The key is `authfail:{client_bucket(ip)}` — IPv6
clients share one budget per /64 — and the MCP endpoint charges the same one.

### Audit rows are budgeted

Three rejections used to append one durable audit row per request with no limit
of their own: a request with **no credential** (deliberately not charged to the
`authfail` window above, since it is not a guess), a **presented credential that
did not verify** (charged to that window only up to its limit, and not at all
once it is disabled), and an authenticated principal refused with **`403`**
(rejected before the per-identity limiter). With a durable audit sink each row is
an fsync'd transaction, kept for the retention horizon, so a loop of
unauthenticated requests was a disk and executor amplifier even behind a per-IP
proxy cap.

`AuditBudget` (`_audit_budget.py`) now sits in front of those writes, on the same
`RateLimiter` and under its own keys (`auditbudget:{kind}:…` per source,
`auditbudget-all:{kind}` for the ceiling below), never the `authfail` one. Each
outcome has **its own** budget: one cannot spend another's.

| Outcome (`kind`) | Budget is per | Rows recorded verbatim |
| --- | --- | --- |
| no credential (`unauthorized`, `401`) | client bucket (IPv6 by /64) | `AUTH_FAILURE_LIMIT_PER_MINUTE` (20 when that is unset) |
| a credential that did not verify (`invalid_credential`, `401`) | client bucket | the same count, separately |
| authenticated but lacking the role (`forbidden`, `403`) | the credential that authenticated | 5x the above |

A `403` is budgeted per **credential**, not per principal: with
`API_KEY_PER_KEY_PRINCIPAL=false` every API key of a role class maps to one
principal (`user-api`, `admin-api`, `job-service`, `scoped-api`), so a budget on
the principal would let one holder of a user-level key spend all the others'
(by default each key is its own principal, and the budget stays per credential
all the same). The key is the SHA-256 credential digest (the same
function the request limiter's per-key bucket uses, applied to the header that
*authenticated*, never to a header a caller can vary beside it), so it is never
the credential itself in a Redis key, a log line or a metric label. A JWT/OIDC
principal keys on tenant and user, whichever token carries it.

Across all sources of one outcome a **ceiling** of `GLOBAL_BUDGET_FACTOR` (10)
times the per-source budget bounds the rows per window, so a flood that rotates
its source cannot write `budget x sources` rows. It is charged only for rows that
passed their own source's budget, so one noisy source cannot spend it. No setting
was added: both sizes derive from `AUTH_FAILURE_LIMIT_PER_MINUTE`.

The first events of a burst are written exactly as before, which is the
evidence an investigation needs. Each event past a budget is counted in
`security_events_total{reason="audit_suppressed"}` and folded into **one**
summary row per source and window, written when the window closes (and by the
shutdown flush, so it is not lost with the process): `AUTH_FAILED`,
`success=false`, `action` `unauthorized_suppressed`, `invalid_credential_suppressed`
or `forbidden_suppressed`, with `details.suppressed` (the count),
`details.window_seconds`, `details.source` (a `403` for an API key names it by an
8-character digest fingerprint, `default:user-api:api:1a2b3c4d`),
`details.kind`, `details.scope` (`source`), `details.budget` (the rows allowed),
`details.paths` (at most five distinct paths) and a `details.summary` sentence
("N further AUTH_FAILED (unauthorized) events suppressed for <source> within
60s"). Events held back by the ceiling are one more summary per outcome and
window, `details.scope = "all_sources"`, `details.source = "*"` and
`details.sources` (at most five of the suppressed sources). The
`AUDIT | AUTH | …` log line is still written for every request.

The budget applies only while a sink other than the plain logger is attached
(`AUDIT_ENABLED` with a database or file sink): the logger sink costs nothing
per row, and the `AUDIT | AUTH | …` log line is written regardless, so a
deployment without a durable trail pays no extra limiter round trip per
rejected request. With one, a request costs **one** limiter round trip
(`RateLimiter.charge_pair`: the source's window is charged and, only when it
admits the row, the ceiling's, in one Lua step with a shared hash tag, with the
verdicts of two `charge` calls in series). A source (or, for the ceiling, the
whole outcome) already found over budget is not looked up again for one second
(`OVER_MEMO_SECONDS`, at most 1024 verdicts remembered): its events are folded
into the summary at memory speed, so a flood from one source costs no limiter
round trip at all after the first. The memo can only delay re-admission by that
second; it never admits anything.

The budget decides about an audit row, never about a response or an alert: the
client gets the same `401`/`403` it always did, and the check
(`RateLimiter.charge`, below) neither raises nor moves
`security_events_total{reason="rate_limited"}`, the counter that means a request
was throttled. With Redis down it counts in the limiter's per-process window
whatever `RATE_LIMIT_FAIL_MODE` says (a `503` belongs to a request gate), and
logs the outage at most once a minute rather than once per rejected request; a
limiter that breaks outright records the event, because losing evidence is the
worse failure. Rows for a reserved-tenant refusal are not budgeted (they need a
verified credential).

### RateLimiter

A distributed **sliding-window** limiter keyed by `role:credential`/IP, backed
by Redis with an in-memory fallback when Redis is unavailable. It lives in
`baselith/core/middleware/rate_limiter.py` (re-exported from `security` for backward
compatibility), emits the `security_events_total` Prometheus counter, and
raises `429` over the limit. The module exposes a lazy `rate_limiter` proxy
that resolves the shared instance on access.

A plain fixed window admits up to **2x** the limit across a boundary (N
requests at t=59s, N more at t=61s). The limiter instead keeps one counter per
window *index* (`floor(now / window)`) and weights the previous window by how
much of it still overlaps the trailing `window` seconds:

```text
estimate = previous * (window - elapsed) / window + current
```

`estimate > limit` rejects, so the boundary burst is refused while steady
traffic at the limit is admitted. Both counters are bumped/read in **one**
atomic Lua round trip (`INCR` the current window with a first-hit `EXPIRE` of
two windows, `GET` the previous one) — the same per-request Redis cost as the
old fixed window. The two keys carry a Redis Cluster hash tag
(`{prefix:identifier}:index`) so a multi-key script is valid on a cluster.
`Retry-After` / `RateLimit-Reset` are solved from the same model: the time at
which one more request would fit under the limit, inside the current window
or, when it is already full, after the rollover.

The in-memory fallback prunes expired entries **amortized**: at most one O(n)
sweep per 100 checks, and only once the map exceeds 1000 entries. The
unamortized version swept on *every* check past the threshold — under one
global lock, exactly when Redis is down and load is at its worst. Pruning only
drops stale windows, so within one window an address-rotating client was
bounded by nothing; the map now has a hard ceiling of **10 000** entries
(`RateLimiter._FALLBACK_MAX_ENTRIES`), past which the oldest are evicted first.

Unauthenticated identifiers are keyed by `client_bucket(ip)` — the per-role
`{tenant}:{role}:{ip}` key and the auth-disabled `default:anonymous:{ip}` key
alike — so an IPv6 client cannot mint a fresh budget per address: its whole
/64 shares one. IPv4 addresses are used as-is.

An authenticated request's bucket follows the credential that authenticated it:
`{tenant}:{role}:jwt:{user_id}` for a bearer token, `{tenant}:{role}:api:{digest}` for an API key,
whether it arrived as `X-API-Key` or as `Authorization: ApiKey <key>`. The `X-API-Key` header
is not consulted when `Authorization` carries the key, so a caller cannot get a new bucket per
request by varying a throwaway header beside a working key.

A Redis client is built only when the deployment **declares** Redis
(`CACHE_BACKEND=redis`, the same rule as the API-key denylist and the admin
lockout); otherwise the per-process window is the design and no check dials an
address nothing listens on (before, every check did, failed, and logged). After a
Redis failure the limiter does not ask Redis again for 3 seconds
(`_CIRCUIT_OPEN_SECONDS`): requests in that window get the answer a failure
gives, the process-local window or, under `RATE_LIMIT_FAIL_MODE=closed`, the same
`503`, so the configured fail mode is unchanged; a closed deployment can see up to
3 s of extra `503` after Redis returns.

`check()` is the request gate: it raises `429` (and bumps
`security_events_total{reason="rate_limited"}`) over the limit, or `503` under
`RATE_LIMIT_FAIL_MODE=closed` when Redis is down, and warns about a Redis failure
at most once a minute. `charge(identifier, limit, window_seconds)` is its non-raising sibling
for a caller that needs an *answer* (the audit budget above): same window and
counting, returns `True` while within the limit and `False` once over it, never
raises 429/503, never moves the `rate_limited` counter, falls to the per-process
window on any Redis problem whatever the fail mode, and logs such an outage at
most once a minute (`_quiet_log.warn_at_most_once_a_minute`).

### Admin Basic-Auth helpers & lockout

For the HTTP Basic Auth admin surface, the module exposes module-level helpers
backed by `SecurityManager`:

- `verify_admin_password(candidate)` — compares against `ADMIN_PASS` or, when
  set, an Argon2id or PBKDF2-SHA256 `ADMIN_PASS_HASHED` digest (chosen by
  its prefix; constant-time compare).
- `verify_admin_password_async(candidate)` — same check, but offloads the
  PBKDF2 derivation to a worker thread (inside a bounded slot pool, skipped
  for a credential verified within the cache TTL) so a slow hash never
  blocks the event loop.
- `authenticate_admin_basic(client_ip, username, password)` — the whole
  admin Basic-auth sequence, and what the admin dependency uses: lockout
  check, PBKDF2 verification in one of `KDF_MAX_CONCURRENCY` (**2**) slots
  with the lockout **re-checked and the failure recorded inside the slot**,
  counter cleared on success. The older check → verify → record sequence
  was check-then-act, so a burst of 500 concurrent guesses all passed the
  up-front check; now at most the threshold plus the slot count get a
  derivation. Keyed by `client_bucket(ip)` — IPv4 as-is, IPv6 by /64.
- `check_admin_lockout(ip)` — raises `429` while a source is locked, or while
  the global failure ceiling is tripped and the source has not signed in as
  admin within the last 12 hours (the same `429` body for both, raised before
  any credential is compared). The source's counter and the ceiling's flag are
  read in one `MGET`; the call returns the counter it read (`0`: none; `None`:
  not read from Redis), which `authenticate_admin_basic(..., lockout_checked=True,
  failures_seen=...)` uses so a caller that has just checked does not make the
  same check again, and a success does not `DEL` a counter it has just seen
  absent. The check inside the KDF slot is never skipped.
- `record_admin_failure(ip)` — increments the source's failure counter and
  charges the failure to the global ceiling (only failures are charged).
- `clear_admin_failures(ip, known_clean=False)` — clears it after a successful
  login (`known_clean=True` skips the Redis `DEL`).
- `remember_admin_source(ip)` (on the manager) — marks a source as one that
  authenticated as admin; `authenticate_admin_basic` calls it on every success.

Lockout policy: **5 failures** within a 60s window locks the account for
**15 minutes**, tracked in Redis with an in-memory fallback. Recording a
failure is **one atomic Lua step** (`INCR`, arm the 60s window on the first
hit, stretch the TTL to the full lockout at the threshold) rather than an
`INCR` followed by separate `EXPIRE` calls: the old pair cost up to three
round trips per bad login and, if the process died between the two, left a
counter with **no TTL** — a permanent lockout for that IP. The script also
re-arms the window on any key it finds without a TTL, healing such
leftovers.

With `CACHE_BACKEND=redis` declared and Redis unreachable in production the
lockout fails closed (privileged auth answers 503); `BASELITH_LOCKOUT_FAIL_OPEN`
opts into availability instead ([Security › Hardening Environment Flags](../advanced/security.md#hardening-environment-flags)).
It is read by the shared boolean parser, so surrounding whitespace is ignored
and an unrecognised value keeps it off with a warning
([Configuration › Boolean environment flags](config.md#boolean-environment-flags)).

The **global ceiling** (`_admin_throttle.py`) bounds what the per-source lock
cannot: a guesser with many addresses. Failures from every source feed one
shared sliding window (the rate limiter's `charge`, Redis across replicas); past
`5 x 10 = 50` in a window the throttle trips for one window. While tripped,
sources that signed in as admin within 12 hours (`KNOWN_SOURCE_TTL_SECONDS`, at
most `KNOWN_SOURCES_MAX` = 1024 held per process, also in Redis when there is
one) are untouched; any other source gets the lockout's `429` before its
credential is compared, so the refusal confirms nothing. Neither number is a
setting. See [Admin Account Lockout](../advanced/security.md#admin-account-lockout)
for what it does and does not protect. The admin router
(`baselith/plugins/api_routers/routes/admin.py`) wires these into its `verify_credentials`
dependency. The lockout state and checks live in `AdminLockoutMixin`
(`baselith/core/middleware/_admin_lockout.py`), mixed into `SecurityManager` — the
public helpers above are unchanged.
