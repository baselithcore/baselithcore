---
title: REST API
description: HTTP endpoints of the system
---

The system exposes a **REST API** based on FastAPI that provides programmatic access to the framework's functionality. Each plugin can extend the API with its custom endpoints.

---

## API Architecture

```mermaid
graph LR
    Client[HTTP Client] --> Router[FastAPI Router]
    Router --> Core[Core Routers]
    Router --> Plugins[Plugin Endpoints]

    Core --> Chat[Chat]
    Core --> Index[Indexing]
    Core --> Admin[Admin]
    Core --> PluginMgmt[Plugin Management]
    Core --> A2A[A2A Discovery]

    Plugins --> Custom[Custom Plugins]
```

**Base URL**: `http://localhost:8000` (configurable via `HOST` and `PORT`,
defaults `0.0.0.0` / `8000`)

!!! info "No global `/api` prefix"
    The framework's application routers ship in the `api_routers` plugin
    (`baselith/plugins/api_routers/*`; the modules under `baselith/core/routers/*` are thin
    re-export shims). They are mounted **without** a global `/api` prefix, so
    the chat endpoint is `POST /chat`, not `POST /api/chat`. The plugin
    management, Backstage, and frontend-manifest surfaces are the routers that
    actually live under `/api/...` (see below).

The clean Docker Core profile can start without the legacy `api_routers` plugin.
Its fallback exposes `/health` and `/health/ready`; those minimal responses do
not certify every optional service or plugin. Missing legacy application routes
remain unavailable. The fallback admin credential dependency returns 404 when
the admin router plugin is absent; it does not grant access. See the
[Docker Core runbook](../getting-started/docker-core.md) for installation checks.

!!! info "The site root `/`"
    No route is registered at `/`, so the bare hostname answers `404`: the
    homepage of an installation is one of the plugin SPAs it loaded, which the
    framework cannot guess. Setting `BASELITH_ROOT_REDIRECT` to a
    site-relative path (e.g. `/<plugin>/`) makes `GET /` and `HEAD /` answer a
    `307` to it; anything that is not such a path — an absolute URL, a
    protocol-relative `//host`, a backslash, an embedded newline, or `/`
    itself — fails the boot instead of becoming an open redirect.

---

## API Versioning

Every API router is mounted under a **`/v1`** prefix — the stable contract to
pin clients to (both SDKs already do) — and, for backward compatibility, at
its historical unprefixed path:

```text
POST /v1/chat     # versioned — pin clients here
POST /chat        # unprefixed — still served, deprecated
```

Versioned: chat (`/chat`, `/chat/stream`), indexing (`/index/*`, `/reindex`),
feedback, the plugin-management API (`/api/plugins/*`), and the routers the
`api_routers` plugin mounts — `/compliance`, `/approvals`, `/runs`,
`/webhooks`, `/privacy`, `/prompts`, `/agent` and `/evaluation` — and the
WebSocket chat channel (`/v1/chat/ws`, see below).

`GET /v1/evaluation/online/summary` (admin Basic Auth, mounted with
`EVAL_ONLINE_ENABLED`) reports the online evaluator's sample and judge rates,
queue depth and per-intent rolling-window quality — fleet-wide when Redis is
the cache backend, else the serving worker's, as its `scope` field (`fleet` /
`worker`) says; 503 while the service is not running. See
[Evaluation › Online evaluation](../core-modules/evaluation.md#online-evaluation).

The unprefixed copies are **deprecated**: their operations carry
`deprecated: true` in the OpenAPI document, and every response they produce —
errors included — carries the runtime signal:

```http
Deprecation: @1791072000
Link: </v1/chat>; rel="successor-version"
```

`Deprecation` ([RFC 9745](https://www.rfc-editor.org/rfc/rfc9745)) is the
date the unprefixed path was deprecated (2026-10-04); the `Link`
([RFC 5829](https://www.rfc-editor.org/rfc/rfc5829) `successor-version`) names
the `/v1` path to move to. Both headers are CORS-exposed. No removal date is
set yet; a `Sunset` header will announce one.

Not versioned (one unprefixed path, never deprecated): health and readiness
probes, `/metrics`, `/status`, `/admin/*`, the console, Backstage, discovery
(`/.well-known/*`) and MCP — probes, Prometheus, nginx and the Helm chart
address them directly. `/metrics`,
`/status` and `/admin/tenants` keep their historical `/v1` aliases.

The WebSocket chat channel is served at **`/v1/chat/ws`** (canonical) and at
`/chat/ws`, which is **deprecated** but carries no runtime signal: a WebSocket
handshake has no response a client reliably reads `Deprecation`/`Link`
headers from, so the deprecation is announced here only. Move WebSocket
clients to `/v1/chat/ws`.

Each `/v1` operation has a short, version-free OpenAPI `operationId`,
`{tag}_{handler}` — `webhooks_create_webhook`, `approvals_decide`, `chat` (an
untagged router is grouped by its first path segment) — so a client generated
from the schema gets readable method names and a future `/v2` does not rename
them. The deprecated unprefixed copies keep the id FastAPI derives from the
path (`create_webhook_webhooks_post`), unchanged, and the operational surface
(probes, `/admin/*`, discovery, MCP) keeps its ids too. The ids are still
distinct, so a schema never carries a duplicate.

Set `API_V1_ENABLED=false` (or `0`/`no`/`off`) to disable the `/v1` copies;
the unprefixed paths are then the only ones and are not marked deprecated.
Any other value keeps `/v1` mounted: `on` and `1`/`true`/`yes` mean enabled,
and an unrecognised value keeps the default and logs a warning.

---

## Browser clients (CORS)

Only the origins listed in `ALLOW_ORIGINS` may call the API from a browser;
the default is empty, which blocks every cross-origin request — the right
posture for an API with no browser front end. Credentials are allowed for a
concrete origin list and disabled under the `*` wildcard, which is the
standard rule (a wildcard and credentials cannot be combined).

Allowed request headers (anything else fails the preflight): `Content-Type`,
`Authorization`, `X-API-Key` (the TypeScript SDK's API-key header),
`X-Requested-With`, `X-Request-ID`, `Idempotency-Key`, `Accept`, `Origin`, the
MCP Streamable HTTP headers `Mcp-Session-Id`, `Mcp-Protocol-Version`,
`Mcp-Method` and `Mcp-Name`, and `Last-Event-ID` (SSE resumption).

**`Idempotency-Key` on mutating requests.** An authenticated `POST`/`PUT`/
`PATCH`/`DELETE` carrying `Idempotency-Key` has its response stored and replayed
(with `Idempotency-Replayed: true`) for a retry with the same key and
credential. The key is bound to the request body and query string: reusing it with a
**different body** or a **different query string** returns `422` rather than the first request's response, and
a retry while the original is still running returns `409`. Only requests with a
credential that authenticates and that match a route are stored; `404`, `405`,
`5xx` and retryable statuses never are. See
[IdempotencyMiddleware](../core-modules/middleware.md#idempotencymiddleware).

Eleven response headers are **exposed** to the calling script, since a browser
cannot read any other: `X-Request-ID` (the correlation id to quote in a bug
report), `traceresponse` (the W3C trace of the call, present when the request
was traced — see
[RequestIdMiddleware](../core-modules/middleware.md#requestidmiddleware)),
`Idempotency-Replayed`, `Retry-After`, `Mcp-Session-Id` (how an
MCP browser client learns its session id from the `initialize` response),
`Deprecation` / `Link` (the [deprecated-path signal](#api-versioning)), and
`RateLimit-Limit` / `RateLimit-Remaining` / `RateLimit-Reset` (the
[429 field set](#rate-limiting)), and `X-Baselith-Run-Id` (the run behind an
answer, see [below](#stop-or-follow-your-own-run)).

A preflight answer stays cacheable in the browser for **7200 seconds**. The
framework default is Starlette's 600s, at which a dashboard making
credentialed JSON calls re-asks `OPTIONS` for every distinct URL every ten
minutes — a full round trip that gates the real request. 7200s is the ceiling
Chromium honours (Firefox allows up to 86400). The price is latency on a
policy change: a browser tab that is already open picks up an edited
`ALLOW_ORIGINS`, method or header list within two hours rather than ten
minutes, so widen the lists before you need them and treat narrowing as a
change that reaches clients slowly.

---

## Error Envelope

Every error — framework exceptions, `HTTPException`, request-validation
failures and uncaught exceptions alike — is rendered by `baselith/core/api/errors.py`
as an [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) problem document
(`Content-Type: application/problem+json`), so the API never emits two error
shapes. The `request_id` matches the `X-Request-ID` response header; when the
request was traced, `trace_id` matches the trace id in the `traceresponse`
header, so the error leads straight to the request's waterfall and log lines:

```json
{
  "type": "urn:baselith:error:not_found",
  "title": "Not Found",
  "status": 404,
  "detail": "Run 'abc' not found.",
  "instance": "/runs/abc/history",
  "code": "not_found",
  "request_id": "…",
  "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736"
}
```

| Member | Meaning |
|---|---|
| `type` | `urn:baselith:error:<code>` — stable machine classifier |
| `title` | HTTP status phrase |
| `status` | HTTP status code |
| `detail` | Human-readable explanation (an `HTTPException.detail` string lands here unchanged) |
| `instance` | Request path |
| `code` | Stable error code (extension member) |
| `request_id` | Correlation id (extension member) |
| `trace_id` | W3C trace id, 32 hex digits (extension member; present only when the request was traced) |
| `error_type` | Server-side exception class name (extension; omitted for uncaught exceptions and framework errors mapped to 5xx, so internals are not fingerprinted) |
| `errors` | Per-field `{type, loc, msg}` list — request-validation failures only |

Stable `code` for an `HTTPException`, by status (any other status maps to
`http_error`):

| Status | `code` |
|---|---|
| 400 | `bad_request` |
| 401 | `unauthorized` |
| 403 | `forbidden` |
| 404 | `not_found` |
| 405 | `method_not_allowed` |
| 406 | `not_acceptable` |
| 409 | `conflict` |
| 410 | `gone` |
| 413 | `payload_too_large` |
| 415 | `unsupported_media_type` |
| 422 | `unprocessable_entity` |
| 429 | `rate_limited` |
| 500 | `internal_error` |
| 502 | `bad_gateway` |
| 503 | `service_unavailable` |
| 504 | `gateway_timeout` |

A route that raises a structured `HTTPException(detail={"code": ..., "message": ...})`
promotes its own `code` (for example the step-up MFA gate's `mfa_required`)
and its `message` becomes `detail`. Response headers attached to the exception
(`WWW-Authenticate` on 401, `Retry-After` on 429) are preserved.

Status mapping for framework (`BaselithError`) exceptions:

| Exception | Status | `code` |
|---|---|---|
| `ItemNotFoundError`        | 404 | `not_found` |
| `DuplicateRegistrationError` | 409 | `conflict` |
| `PluginConfigError`        | 400 | `invalid_configuration` |
| `PluginIntegrityError`     | 403 | `integrity_error` |
| `PluginDependencyError`    | 409 | `dependency_error` |
| other `BaselithError` / uncaught | 500 | `internal_error` |

Authorization, quota and budget failures raised by the guards and middleware:

| Exception | Status | `code` |
|---|---|---|
| `InsufficientPermissionsError` (missing role) | 403 | `insufficient_permissions` |
| `InsufficientScopeError` (missing capability)  | 403 | `insufficient_scope` |
| `QuotaExceededError` (usage budget) | 429 | `quota_exceeded` |
| `BudgetExceededError` (per-request cost budget) | 429 | `budget_exceeded` |

Database outages are infrastructure conditions, not defects:

| Exception | Status | `code` |
|---|---|---|
| `psycopg_pool.PoolTimeout` (no connection within `DB_POOL_TIMEOUT`) | 503 | `service_unavailable` |
| `psycopg.OperationalError` (connection refused, server shut down, query cancelled) | 503 | `service_unavailable` |

Both carry `Retry-After: 5`; the driver's class and message (which can name
the database host) are logged at WARNING and never returned to the caller.

Refusals answered before any route runs are problem
documents too — same media type, `request_id` and `instance`:

| Layer | Status | `code` |
|---|---|---|
| `CostControlMiddleware` (per-request budget; `Retry-After` when the breach carries a hint) | 429 | `budget_exceeded` |
| `PluginActivationMiddleware` (plugin failed to activate / not ready; `Retry-After` during the backoff) | 503 | `plugin_unavailable` |
| A route of a plugin that is disabled or not running (no `Retry-After`) | 503 | `plugin_unavailable` |
| `CSRFOriginMiddleware` (cross-site state-changing request) | 403 | `csrf_origin_rejected` |
| `IdempotencyMiddleware` — key too long | 400 | `idempotency_key_invalid` |
| `IdempotencyMiddleware` — same key still in flight | 409 | `idempotency_key_in_flight` |
| `IdempotencyMiddleware` — same key, different body or query | 422 | `idempotency_key_mismatch` |

A budget breach never names the configured thresholds: `detail` is the fixed
`"Request budget exceeded for this deployment."` whether the middleware or the
exception handler answers it; the limits are in the operator log.

Request-validation failures return **422** with code `validation_error`,
`detail` `"Request validation failed."` and the per-field list under `errors`
(the offending `input` is deliberately dropped, so a submitted secret is never
echoed back). Uncaught exceptions return **500** with code `internal_error`
and a generic `detail` — check the logged traceback by `request_id`. The
`500` is rendered by `UnhandledErrorMiddleware` inside the request-id,
security-header and CORS layers, so it carries the `X-Request-ID` header, a
non-null `request_id` member, the security headers and — for an allowed
browser origin — `Access-Control-Allow-Origin`, like every other error. See
[UnhandledErrorMiddleware](../core-modules/middleware.md#unhandlederrormiddleware).

---

## Pagination

The list endpoints of the API routers share one **cursor** contract
(`baselith.core.api.pagination.page_params` + `paginated`):

- Query: `limit` — `1..200`, default `50` (the bounds are in the OpenAPI
  schema; out of range is a `422`) — and `cursor`, the opaque `next_cursor` of
  the previous page.
- Body: the endpoint's historical list key (`systems`, `endpoints`,
  `history`, …) holding **this page**, `count` (items in this page),
  `next_cursor` (`null` on the last page) and `has_more`. A client that
  ignores the two new members keeps working; it just sees the first page.

```bash
GET /v1/webhooks/deliveries?limit=50
# → { "deliveries": [...], "count": 50, "next_cursor": "eyJvZmZzZXQiOjUwfQ", "has_more": true }
GET /v1/webhooks/deliveries?limit=50&cursor=eyJvZmZzZXQiOjUwfQ
```

| Endpoint | List key | Notes |
| -------- | -------- | ----- |
| `GET /webhooks`, `GET /webhooks/deliveries` | `endpoints`, `deliveries` | |
| `GET /compliance/systems`, `/pending-registration` | `systems` | |
| `GET /compliance/automated-decisions` | `activities` | `in_scope` counts the whole registry |
| `GET /prompts` | `prompts` | sorted by name; `total` counts every prompt |
| `GET /runs` | `runs` | newest first; keyset cursor on `(updated_at, run_id)` |
| `GET /runs/{run_id}/history` | `history` | |
| `GET /approvals` | `pending` | newest first; keyset cursor on `(updated_at, run_id)` |

`GET /approvals` lists only runs whose status is `awaiting_approval` (crash
recovery rows are never scanned) and loads only the page's checkpoints. It reads
them through `load_checkpoints`
(`baselith/core/orchestration/checkpoint_projection.py`): one
`run_id = ANY(...)` statement on a store that implements `load_many` (the
Postgres store), instead of one statement and one pooled connection per run. A
run that cannot be read is left out of the page rather than failing it. Its cursor is a keyset, so a decision landing between two page
fetches — which removes that run from the listing — never makes the next page
skip or repeat an entry. The listing covers the 500 most recent pending runs;
a fuller backlog logs `approvals_listing_window_full`.

`POST /approvals/{run_id}/resume` answers `409` while another replica holds
the run's lease (the run is still executing there); retry once the lease
expires. It also answers `409`, with code `run_not_orchestrated`, for a run that the
orchestrator did not start: what started it goes on by itself once the decision is
recorded. A resumed run gets back its persisted inputs (strategy, tool names,
history) and budget counters.

`POST /approvals/{run_id}/decision` takes `approved` (required) plus
`tool_name` and `args_digest`: the values `GET /approvals` returned under
`pending_approval`, echoed so the decision binds to the request the reviewer
read. A request holds **one** decision. The answers:

| Status | `code` | Meaning |
| ------ | ------ | ------- |
| `200` | | Recorded. The body is `{"run_id", "recorded": true, "approved", "bound"}`; `bound` is `true` when `tool_name` and/or `args_digest` was sent and checked, `false` when neither was. |
| `404` | `not_found` | The run is unknown or holds no pending approval. |
| `409` | `approval_mismatch` | The pending request is not the one the body names (the run moved on to another call, a stale listing, a retried POST). Nothing is recorded. |
| `409` | `approval_already_decided` | The request already holds a decision; it is not replaced. |
| `409` | `approval_conflict` | The checkpoint kept changing under the write; read it again. |

Omitting both `tool_name` and `args_digest` still works but is **deprecated**:
the decision then applies to whatever the run holds pending when it arrives
(it still cannot replace an earlier decision), the response says
`"bound": false`, and the server logs `approval_decision_unbound`. A request
bound by name only (no `args_digest` in the listing) is bound with `tool_name`
alone. The reviewer recorded is the shared admin credential
(`http_basic_admin`), so the audit trail says an administrator decided, not
which person.

Cursors are **opaque** — do not parse or construct them; the server may change
the encoding. An invalid cursor returns `400`. Older operator surfaces keep
their own scheme:

| Endpoint | Scheme |
| -------- | ------ |
| `GET /admin/tenants` | `limit` (default 100, max 500) + `offset` |
| `GET /admin/dlq` | `limit` (default 50, max 500) + `offset` |
| `GET /feedbacks` | `limit` only (default 50, max 200), newest first |

---

## Usage quotas

Beyond per-minute [rate limiting](../core-modules/auth.md#api-key-hashing),
identities can carry **persistent usage budgets** per calendar window (daily /
monthly), enabled with `QUOTAS_ENABLED=true`. When an identity exhausts a
window, requests return `429` until the window resets, with `Retry-After` set
to the seconds left in that window (until midnight UTC, or the first of next
month). An unreachable quota store answers `503` with `Retry-After: 5`.
Limits default per identity and can be raised per key. A request that is
admitted but then answered `401`/`403`/`404`/`405`/`409`/`429`/`503`, or
answered from the idempotency store (`Idempotency-Replayed`), does not spend
a unit; a per-request cost-budget `429` (`budget_exceeded`) does, because the
handler ran first. See
[Usage Quotas](../core-modules/quotas.md).

---

## Authentication

The framework uses two distinct schemes depending on the surface:

| Surface | Scheme | Dependency |
| ------- | ------ | ---------- |
| Chat (REST + WebSocket), async agent runs, `POST /feedback`, frontend manifest, webhooks / privacy / compliance (plus a capability scope) | API key or Bearer token | `require_user` |
| `GET /feedbacks` | API key or Bearer token (`admin` role) | `require_admin` |
| Plugin management and updates, `GET /status` | API key or Bearer token (`admin` role of the [platform tenant](../advanced/security.md#platform-tenant)) | `platform_admin` |
| Indexing, Backstage | API key or Bearer token (`admin` or `job` role of the platform tenant) | `platform_admin_or_job` |
| Admin HTML/analytics/DLQ, `/admin/status`, `/admin/reindex`, tenant admin, prompt catalog, `/runs`, `/approvals`, `/metrics` (while `METRICS_AUTH_REQUIRED=true`, the default) | HTTP Basic Auth | `verify_credentials` |

### API Key / Bearer token

Most programmatic endpoints accept either an `X-API-Key` header or an
`Authorization: Bearer <token>` header. The `SecurityManager` resolves the
caller's role (`user`, `admin`, `job` — a `service` identity is treated as
`job` — or `scoped` for least-privilege keys, which only `require_user`
admits) — a `scoped` identity is then held to the route's capability: `chat:write`
for `POST /chat`, `POST /chat/stream`, the chat WebSocket and
`POST /agent/async`, `POST /agent/runs/{run_id}/cancel` and
`POST /agent/runs/{run_id}/messages`, `chat:read` for
`GET /agent/status/{task_id}` and `GET /agent/runs/{run_id}/events`,
`feedback:write` for `POST /feedback`; without it the answer is `403`
`insufficient_scope` (close code `4403` on the WebSocket) — and applies per-role rate limits through the sliding-window
[`RateLimiter`](../core-modules/middleware.md#ratelimiter) — the only limiter
in the stack; no secondary per-route limiter is initialised at startup. HTTP
Basic credentials are not read on these routes.

```bash
curl -H "X-API-Key: your-api-key-here" \
  -H "Content-Type: application/json" \
  -d '{"query": "Hello"}' \
  http://localhost:8000/chat
```

### Capability scopes & federated SSO

Beyond coarse roles, identities can carry fine-grained **capability scopes**
(`resource:action`, e.g. `webhooks:write`) — mint least-privilege keys via
`API_KEYS_SCOPED` and enforce them with `enforce_scopes` / `@require_scopes`. A
denied check returns **403** with code `insufficient_scope`.

Bearer tokens may also be issued by an external **OpenID Connect** provider
(Okta/Auth0/Azure AD/Keycloak): set `OIDC_ENABLED=true` + `OIDC_ISSUER` +
`OIDC_AUDIENCE` and the framework validates the IdP token (local HS256 is tried
first, OIDC as fallback). Full details — scope grammar, role map, claim
mapping — are in [Authentication & Authorization](../core-modules/auth.md).

### HTTP Basic Auth (Admin)

The admin dashboard, analytics and DLQ, tenant management, the prompt
catalog, the `/runs` and `/approvals` operator APIs, and `/metrics` (unless
`METRICS_AUTH_REQUIRED=false`) are protected by **HTTP Basic Auth**, not
API keys. Credentials are read
from the security config (`ADMIN_USER` / `ADMIN_PASS` or `ADMIN_PASS_HASHED`).
Repeated failures trigger an account lockout (5 failures → 15-minute lock).

```bash
curl -u admin:password http://localhost:8000/admin/data
```

!!! note "No JWT login endpoint"
    There is **no** `POST /api/auth/login` route that returns an
    `access_token`. `baselith/core/auth/jwt.py` exists as a token-handling library used
    by the API-key/Bearer pipeline, but the framework does not expose a
    username/password login route. Admin access is HTTP Basic Auth.

---

## Chat

Mounted by the `api_routers` plugin (`baselith/plugins/api_routers/routes/chat.py`). The whole
router requires authentication (`Depends(require_user)`), so both endpoints
accept the `user`, `admin`, or `job` roles.

### `POST /chat` - Send Message

Main endpoint to interact with the system. Delegates to `ChatService`, which
handles retrieval, reranking, caching, and response generation.

**Request**:

```bash
curl -X POST http://localhost:8000/chat \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your-api-key" \
  -d '{
    "query": "What is the capital of France?",
    "conversation_id": "user123-session",
    "stream": false
  }'
```

**Request Body** (`ChatRequest`, rejects unknown fields):

```json
{
  "query": "string",                 // User query (required, 1–8000 chars)
  "conversation_id": "string",       // Conversation/session id (optional)
  "stream": false,                   // Compatibility flag; use /chat/stream
  "rag_only": false,                 // Restrict to retrieval-only answers
  "kb_label": "string",              // Collection to search (optional; see below)
  "tenant_id": "string",             // Accepted, ignored: tenant comes from identity
  "max_response_tokens": 2000        // Upper bound 1–16000 (optional)
}
```

**Response** (`ChatResponse`):

```json
{
  "answer": "The capital of France is Paris.",
  "conversation_id": "user123-session",
  "metadata": {},
  "sources": [],
  "awaiting_approval": false,
  "run_id": "chat-5f0c…",
  "pending_approval": null,
  "error": false,
  "error_code": null
}
```

`kb_label` names the vector-store collection to search. Only the default collection and
the ones listed in `KNOWLEDGE_COLLECTIONS` can be named; any other answers `403`
(`insufficient_permissions`), on `/chat` and `/chat/stream` alike.

**A failed run.** `error` is `true` when the run failed, `error_code` says why, and
`answer` is then only the failure notice. It is not recorded in the conversation
history.

| `error_code` | Meaning | Status with `CHAT_ERROR_STATUS_CODES=true` |
|---|---|---|
| `budget_exceeded` | A token, cost, graph or SQL cap of the request, the deployment or the tenant stopped it | `429` |
| `provider_unavailable` | The model, or a service the answer needs, was unreachable, overloaded or too slow | `503` |
| `run_failed` | Anything else | `500` |
| `input_blocked` | A guardrail refused the request | `200` |
| `invalid_request` | No handler can serve what was asked (no image to analyze, an unknown strategy) | `200` |

By default every row answers **`200`**, as it always did, so a client has to read
`error`. With `CHAT_ERROR_STATUS_CODES=true` a failed run answers the status of the
table with a [problem document](#error-envelope) whose `code` is the `error_code` and
which carries the `run_id`. This becomes the default in 2.0. The last two rows are an
answer about the request, not a failure of the service, so they stay `200`. Neither
`429` nor `503` gives the caller's quota unit back: the run did work.

A run that paused for human approval answers `200` with
`"awaiting_approval": true`, the `run_id` to decide and resume
(`POST /approvals/{run_id}/decision`, then `POST /approvals/{run_id}/resume`)
and `pending_approval` (`tool_name`, `category`); `answer` then holds only the
pause notice, and it is not recorded in the conversation history.

---

### `POST /chat/stream` - SSE Streaming

Streaming response useful for long answers displayed progressively.

**Stream safety limits** (enforced server-side):

- **Total response size**: hard-capped at **4 MB** per stream to prevent unbounded memory growth. Streams exceeding this are truncated and a `chat_stream_truncated` warning is logged.
- **Per-chunk size**: hard-capped at **64 KB**. Oversized chunks are split transparently.
- **Wall clock**: `CHAT_STREAM_TIMEOUT_SECONDS` (default `300.0`) bounds the whole response; on expiry the stream is closed cleanly with its terminal `event: done` frame rather than dropped mid-token.
- **Client disconnect**: the generator stops as soon as the client is gone, releasing the upstream LLM call instead of leaving it running (and billing).
- **Heartbeat**: while the model is quiet a `: keepalive` comment frame goes out every `SSE_HEARTBEAT_SECONDS` (default `15`), so a proxy or client idle timeout does not drop a stream that is merely waiting; the client is re-checked on every heartbeat. Comment frames are ignored by every SSE consumer, both SDKs included. One reader task per stream feeds a one-slot queue, so the producer can run one item ahead of the socket; whatever was read ahead is dropped when the stream closes.
- **Identifiers**: `conversation_id`, `kb_label` and `tenant_id` are capped at 128 characters (`422` beyond).
- **Failed run**: the stream ends with the failure notice as its last `data:` frame. With `CHAT_ERROR_STATUS_CODES=true` (the default from 2.0) an `event: error` frame follows it, whose JSON carries the `code` of the table of `POST /chat` above, `detail` and `request_id`. The HTTP status is already sent, so it stays `200`. A stream that breaks half-way ends with the same frame and the code `stream_failed`, whatever the setting.
- **`max_response_tokens`** (optional request field, `1–16000`): client-side upper bound on the number of response tokens. Useful to enforce stricter budgets per request.

**Request**:

```bash
curl -X POST http://localhost:8000/chat/stream \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your-api-key" \
  -d '{"query": "Tell me a long story", "max_response_tokens": 2000}'
```

**Response** (`text/event-stream`):

The endpoint streams the answer as **Server-Sent Events**
(`Cache-Control: no-cache`, `X-Accel-Buffering: no`). One `data:` frame per
model chunk — a chunk containing newlines becomes one `data:` line per line —
and a terminal `event: done` that lets a client tell "the model finished" apart
from "the connection died". Every event carries an `id:`, numbered from `1`
per response:

```text
id: 1
data: Once upon a time...

: keepalive

id: 2
data: and they lived happily ever after.

id: 3
event: done
data: [DONE]

```

The ids tell a client exactly which events it received. A client that lost
the connection re-sends the request — same body, same `Idempotency-Key`, plus
`Last-Event-ID: <last id it holds>`. For an authenticated caller the key names
a durable run, and the answer depends on where that run is:

| Run state | Response |
| --- | --- |
| completed | The recorded answer, re-emitted as the **same events** without running anything; with `Last-Event-ID: n` the response starts at `id: n+1` |
| interrupted (crash, shutdown, disconnect) | The run resumes: recorded model turns and tool calls replay, the answer is generated again. A token stream cannot be continued mid-generation, so when `Last-Event-ID` was sent the response opens with `event: reset` (`data: {"reason":"regenerated"}`, no `id:`): discard the partial text, then render the events that follow, numbered from `1` |
| still streaming on another worker | **409** problem document, before any event |
| awaiting human approval | One event with the pause notice |

Without the key, or from an anonymous caller, every request is a fresh run,
and a `Last-Event-ID` only earns the `event: reset` frame. `X-Request-ID` is
never a replay key.

If the stream fails mid-flight, an `event: error` frame goes out before the
terminal event. Its `data:` is a JSON object with a stable `code`, a fixed
`detail` and the request's `request_id` (the same value as the
`X-Request-ID` response header):

```text
id: 2
event: error
data: {"code":"stream_failed","detail":"stream failed","request_id":"…"}

id: 3
event: done
data: [DONE]

```

The payload is deliberately fixed — the exception text can carry provider
detail, prompt fragments or credentials, and it is already in the server log
under `chat_stream_failed`, keyed by that `request_id`. Servers before this
change sent the bare text `stream failed`; both SDKs accept either form.

**Citations (opt-in).** `POST /chat` returns `sources`; the stream can carry the
same list. Send `X-Baselith-Stream-Events: sources` (a comma-separated list of
the optional events the client understands) and, when the answer cited
documents, one `event: sources` frame arrives after the last text chunk and
before `event: done`:

```text
id: 3
event: sources
data: {"sources":[{"source":"manual.pdf","document_id":"d1","score":0.91,"page":3}]}

id: 4
event: done
data: [DONE]

```

The entries are the ones `ChatResponse.sources` documents (`source`,
`document_id`, `score`, plus `title`, `chunk_index`, `page` when known). Nothing
is sent when no document was cited, when the stream ended early (client gone,
`CHAT_STREAM_TIMEOUT_SECONDS`, an `event: error`), or for a replayed run (the
recorded answer holds no citations). The event is opt-in because a client
released before the SDKs and the bundled web UI learned to skip a named event it
does not handle treats every frame other than `done` and `error` as answer text.
The current SDKs and web UI skip such an event (`reset`, `sources`, any name
added later) and send no such header, so their streams are unchanged; only a
frame with no `event:` field, or `event: message`, is answer text to them. A
cross-origin browser client must also list the header in the server's CORS
allow-list.

---

### WebSocket Chat (`WS /v1/chat/ws`)

Persistent conversational channel (`baselith/plugins/api_routers/routes/chat_ws.py`): one
authenticated connection, many turns. SSE (`POST /chat/stream`) remains the
one-shot streaming surface. Connect to `/v1/chat/ws`; the unprefixed
`/chat/ws` still works but is deprecated (see
[API Versioning](#api-versioning)).

**Handshake authorization** — the handshake runs the *same gate* as
`POST /chat` (`require_user`): the same credentials, sent as handshake headers
(`Authorization: Bearer <token>` / `Authorization: ApiKey <key>`, or
`x-api-key`), the same allowed roles (`user`, `admin`, `job`, `scoped` — a
`guest` identity is refused exactly as on REST), the same per-identity rate
limit and the same per-IP throttle on failed credentials. A rejected handshake
is closed *before* the connection is accepted — no model spend for anonymous
sockets — with the HTTP status the gate would have answered, offset by 4000:

| Close code | Meaning |
| ---------- | ------- |
| **4401** | Authentication required (missing/invalid credential) |
| **4403** | Permission denied for this role |
| **4429** | Rate limit exceeded at the handshake |
| **4503** | Gate unavailable (e.g. fail-closed limiter store) |

**Per-turn metering** — the gate runs again on every turn, so one WebSocket
turn is metered exactly like one REST request. A rate-limited turn costs an
`error` frame (with `retry_after` when the limiter supplied one) and the
connection stays open; a credential that expired or was revoked mid-session
closes the socket with 4401/4403 at the next turn. This is what keeps a
long-lived connection from becoming an unmetered channel — the HTTP body-size,
quota and cost-control middlewares do not see WebSocket scopes, so the turn does
what they do for a request:

- **Quota.** With `QUOTAS_ENABLED`, a turn takes one unit from the caller's
  identity *and* tenant budgets (the same atomic call `QuotaMiddleware` makes;
  anonymous callers are not metered, as on HTTP). A turn over budget is refused
  with an `error` frame (`"Quota exceeded for the daily window"`, or `monthly`)
  carrying `retry_after` — seconds until the window rolls over, as a string — and
  the connection stays open. A quota store that cannot answer refuses the turn
  (`"Quota service unavailable"`, `retry_after` `"5"`) instead of letting it run
  unmetered. The unit is taken once the frame is known to be a real turn, so a
  malformed frame burns none, and it is given back when the turn did no work (the
  chat service failed before it produced a stream); a turn that ran keeps it,
  however it ends (deadline, disconnect, budget breach).
- **Cost budget.** Every turn opens a fresh cost context, so the token,
  graph-query and hop ceilings (`ORCHESTRATOR_LOOP_MAX_TOKENS`, the graph limits)
  apply to a socket as they do to a request. A turn that breaches one ends with
  `{"type": "error", "detail": "Request budget exceeded for this deployment."}`
  (the same fixed text as the REST `429`; the thresholds stay in the server log)
  and the connection stays open.

Cross-site WebSocket hijacking is rejected upstream by the CSWSH origin guard
(`baselith/core/middleware/csrf.py`).

There is no per-identity cap on concurrent sockets: one authenticated caller may
hold as many connections open as the server's own connection limits allow
(`UVICORN_LIMIT_CONCURRENCY`), though every turn on each of them is metered as
above.

**Frames** — the client sends one JSON frame per turn:

```json
{"query": "Tell me a story", "conversation_id": "user123-session"}
```

and receives typed JSON frames back:

| Server frame | Meaning |
| ------------ | ------- |
| `{"type": "chunk", "content": "..."}` | One streamed answer fragment |
| `{"type": "final"}` | The turn is complete — send the next query |
| `{"type": "error", "detail": "..."}` | The frame was rejected (not a JSON object, a binary frame, missing `query`, over-long query), or the turn was refused (rate-limited, quota exceeded or unavailable — then with `retry_after` — or over its cost budget), or it hit its deadline (`"stream timed out"`, followed by `final`), or, with `CHAT_ERROR_STATUS_CODES=true`, the run failed (`"run failed"`, with its `code`); the connection stays open. Every `error` other than the deadline one ends the turn without a `final` |

An inbound frame is limited to **128 K characters** (`MAX_FRAME_CHARS`), checked
before the JSON is parsed — a legitimate frame is a query of at most 8000
characters plus a short `conversation_id`. A larger one closes the socket with
code **1009** (Message Too Big). The ASGI server's own `--ws-max-size`
(`UVICORN_WS_MAX_SIZE`, default 1 MiB, see
[Deployment](../advanced/deployment.md)) still bounds what is *read*; this
bounds what is *parsed*, whatever the deployment passed.

Each turn's stream runs through the **same size guards as SSE** (4 MB total /
64 KB per chunk) and the **same wall-clock budget**
(`CHAT_STREAM_TIMEOUT_SECONDS`, default 300 s), and the query is bound by the
same `ChatRequest` limits as the REST chat surface. The upstream stream is
closed on every exit — deadline, error or client disconnect — so the LLM call
behind an abandoned turn is released instead of running on.

```python
import asyncio
import json

import websockets  # pip install websockets


async def chat() -> None:
    async with websockets.connect(
        "ws://localhost:8000/v1/chat/ws",
        additional_headers={"x-api-key": "your-api-key"},
    ) as ws:
        await ws.send(json.dumps({"query": "Tell me a story"}))
        while True:
            frame = json.loads(await ws.recv())
            if frame["type"] == "chunk":
                print(frame["content"], end="", flush=True)
            elif frame["type"] in ("final", "error"):
                break


asyncio.run(chat())
```

### `POST /agent/async` - Async Agent Run

Enqueues one agent request on the task queue (`baselith/plugins/api_routers/routes/async_runs.py`)
and returns immediately — for runs too long for a synchronous HTTP response.
Authenticated like the chat surface.

```bash
curl -X POST http://localhost:8000/agent/async \
  -H "x-api-key: your-api-key" \
  -H "Content-Type: application/json" \
  -d '{"query": "Summarize the Q3 incident reports"}'
# 202 → {"task_id": "…", "status_url": "/v1/agent/status/…"}
#       Location: /v1/agent/status/…
```

Body: `query` (1–8000 chars, required) and optional `conversation_id` (≤128
chars). The poll URL is returned both as `status_url` and in the `Location`
header, under `/v1` (unprefixed when `API_V1_ENABLED=false`). A queue
outage surfaces as `503`, never a hang. With admission control configured
(`TASK_QUEUE_MAX_QUEUE_DEPTH`, `TASK_QUEUE_MAX_TENANT_INFLIGHT`; both off by
default) the request is refused at the door instead of growing the queue: `503`
when the queue already holds that many waiting jobs, `429` when the caller's
tenant already has that many queued or running, both with `Retry-After`
([Task Queue › Admission control](../core-modules/task-queue.md#admission-control-task_queue_max_queue_depth-task_queue_max_tenant_inflight)).

### `GET /agent/status/{task_id}` - Async Run Status

Polls the TaskTracker record for a run you submitted, with the credentials you
submitted it with: `404` for an unknown task id and for a run another user
submitted (the two look the same, and an admin key gets `404` too), `503` when the
tracker is unreachable. The job itself emits terminal
`agent.completed` / `agent.failed` webhooks (queued through the transactional
outbox when `WEBHOOK_OUTBOX_ENABLED`, so a crash does not lose them), so
subscribers need not poll —
see [Task Queue › Async Agent Runs](../core-modules/task-queue.md#async-agent-runs-agentasync).

### Stop or follow your own run

`GET /agent/runs/{run_id}/events`, `POST /agent/runs/{run_id}/cancel` and
[`POST /agent/runs/{run_id}/messages`](#correct-a-run-while-it-works) let the user
who started a run attach to it, stop it and correct it, with the credentials they chat
with (`ORCHESTRATOR_CHECKPOINT_ENABLED=true`, the default). The admin `/runs`
routes are unchanged.

`POST /chat` and `POST /chat/stream` name their run in the `X-Baselith-Run-Id` response
header; the body of `POST /chat` has it in `run_id` too. An operator explains it with
[`GET /runs/{run_id}`](../core-modules/orchestration.md#explaining-a-run).

```bash
curl -N -i -X POST http://localhost:8000/v1/chat/stream \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"query": "Write a long report"}'
# X-Baselith-Run-Id: chat-5f0c…

curl -X POST http://localhost:8000/v1/agent/runs/chat-5f0c…/cancel -H "X-API-Key: $KEY"
# 202 {"run_id": "chat-5f0c…", "status": "cancel_requested", "delivered": "local"}

curl -N http://localhost:8000/v1/agent/runs/chat-5f0c…/events -H "X-API-Key: $KEY"
```

**Only who started the run.** Ownership is the identity the server recorded when
the run started (user *and* tenant), never something the request says. Anyone
else gets the `404` of an unknown run: another user, another tenant, an
administrator (who has `/runs`), an anonymous caller, and an agent acting for the
user on a run it did not start itself. A run started without authentication
belongs to nobody. Two people sharing one API key are one identity and share its
runs.

**Answers.** The feed and the cancel behave as their
[operator counterparts](#feature-gated-routers) do, with two differences: an
`error` event carries a code (`cancelled`, `budget_exceeded`,
`interrupted_by_shutdown`, `checkpoint_conflict` or `failed`), never the text of an
exception, and a cancel is not counted against the caller's
[quota](../core-modules/quotas.md), so a user with no units left can still stop
the run that used them. Each cancel, refused ones included, is audited as
`run.cancel` with the user's id.

**Eight feeds per user.** A user may hold 8 feeds of their own runs open at once
on one replica (`MAX_OWNER_FEEDS`): an open feed keeps a subscription and reads
the run's checkpoint again on every quiet interval, for as long as its client
stays. One more `GET /agent/runs/{run_id}/events` answers `429`
`application/problem+json` with code `too_many_feeds` and `Retry-After: 5`; a
slot is free as soon as one of the user's feeds closes. The count is per process,
so behind several replicas the total a user can reach is higher. The refusal
comes after the ownership check, so a run that is not the caller's still answers
`404`. The admin feed `GET /runs/{run_id}/events` is not limited this way.

**After a dropped connection**, send the `id` of the last frame you hold and the
feed resumes after it:

```bash
curl -N http://localhost:8000/v1/agent/runs/chat-5f0c…/events \
  -H "X-API-Key: $KEY" -H "Last-Event-ID: 1b9e…"
```

This needs the Redis run-events bridge (`BASELITH_RUN_EVENTS_BRIDGE=redis`), which
keeps a run's progress for 24 hours after its last event. Without the header the
feed opens with everything kept; without the bridge it starts at the moment you
attach. The frames are the run's steps and its outcome, not the words of the answer
as they were streamed: the complete answer is in the `final` frame. An event may
arrive twice under the same `id`.

**What it does not cover.** Closing the connection of `POST /chat/stream` still
cancels its run, so attaching afterwards shows `error: cancelled`; re-send the
request with its `Idempotency-Key` to resume it. A plain `POST /chat` learns no id
until it has answered. A run executing in a queue worker (`POST /agent/async`) is
reached by a cancel or a message when the worker has the Redis bridge on as well;
otherwise the answer is `409` `run_executing_elsewhere`, and the run goes on.

### Correct a run while it works

`POST /agent/runs/{run_id}/messages` tells a run its user started something more,
without stopping it. The agent keeps what it has done and takes the message into
account from its next step.

```bash
curl -X POST http://localhost:8000/v1/agent/runs/chat-5f0c…/messages \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"message": "Only the 2025 figures, and answer in Italian"}'
# 202 {"run_id": "chat-5f0c…", "message_id": "42eb…", "run_status": "running"}
```

`message` is 1 to 8000 characters, trimmed; a run takes 20 messages.

| Answer | Meaning |
| --- | --- |
| `202`, `run_status: running` | stored with the run; read before the agent's next model call, or before it answers |
| `202`, `run_status: awaiting_approval` | stored with the run; read once the run is resumed |
| `404` | no such run, or not one you started ([the rule above](#stop-or-follow-your-own-run)) |
| `409` `run_finished` | the run has ended or is being cancelled |
| `409` `too_many_messages` | the run already holds 20 |
| `409` `run_executing_elsewhere` | another replica executes the run and did not confirm the message within about three seconds. It may still arrive: look for its event before sending it again |
| `409` `run_changed` | the run kept changing while the message was being stored; send it again |
| `422` `message_blocked` | the input guardrails, the ones a chat query passes, refused it |
| `503` | the server is shutting down; send it again |

**Stored is not read.** The run's event feed carries `user_message` with the same
`message_id` when the agent reads the message. A run that ends without that event
did not read it: it had made its last model call, had no step left, or does not read
messages at all ([which agents do](../core-modules/orchestration.md#a-message-from-the-user)).
Send the text as a new request then.

**What it is not.** The step in progress is not interrupted: a tool that is running
finishes first. Text already streamed is not taken back. The message belongs to the
run, not to the conversation, so a later chat turn does not see it in the history.
The route counts against the caller's [quota](../core-modules/quotas.md) like a chat
request. Each message, refused ones included, is audited as `run.message` with the
user's id, the message id and its length, never its text.

---

## Health & Monitoring

### `GET /health` - Health Check

Liveness probe (no auth). Cheap, no dependency checks — fails only if the
process is wedged. Use for the Kubernetes `livenessProbe`.

**Response** (200 OK):

```json
{ "status": "ok" }
```

---

### `GET /health/ready` - Readiness Check

Readiness probe (no auth). Verifies critical dependencies and returns **503**
when the database is unreachable, so Kubernetes drains traffic from the pod
until it recovers. Redis and the vector store are reported but advisory
(Redis falls back to in-memory; recall degrades to keyword search), so
neither gates readiness. `vectorstore` is `false` both when the store is
unreachable and when it answers but the configured collection does not exist
(the server log says which); a provider without a cheap probe (pgvector)
reports `true`. `index` is `false` when this process's last indexing run failed
or was partial; it is advisory too, and the reason is in
[`GET /index/status`](#get-indexstatus). The three probes run concurrently, so a cache miss costs the
slowest probe's timeout rather than the sum of the three. Results are cached
(~30s).

With PostgreSQL down at boot the app still starts — in well under a second,
since every boot step reuses one short reachability probe instead of waiting
out a pool timeout each (see
[PostgreSQL down at boot](../core-modules/db.md#postgresql-down-at-boot-one-probe-not-a-timeout-per-step))
— and this probe answers 503 until the database returns.

Once the process has received SIGTERM/SIGINT it answers **503** with
`{"status": "draining", "services": {}, "cached": false}` immediately — no
dependency check, cached result ignored — so the pod leaves the Service
endpoints while uvicorn finishes in-flight requests, even though its database
is fine. The plugin-less fallback route behaves the same way.

**Response** (200 OK / 503 Service Unavailable):

```json
{ "status": "ready", "services": { "database": true, "redis": true, "vectorstore": true, "index": true }, "cached": false }
```

!!! warning "Some misconfigurations never reach this probe"
    A readiness probe reports on a running app. Three security postures are
    checked *before* the app starts serving and **refuse the boot in
    production** instead of answering 503 — an empty `TRUSTED_HOSTS`, an
    unbound JWT trust perimeter, and a database role that silently bypasses
    row-level security while `DB_RLS_ENABLED=true`
    (`baselith.core.api.startup_checks` → [`baselith.core.db.rls_posture`](../core-modules/db.md#is-row-level-security-actually-enforced)).
    Each names its own auditable opt-out in the failure message. A pod
    crash-looping with one of those errors is not an outage to route around;
    it is the framework refusing to serve behind a perimeter that is not
    there. A fourth check refuses the boot for a different reason:
    `LLM_PREFLIGHT` (`baselith.core.services.llm.preflight`, `auto` = strict in
    production) validates that the deployment will serve from the provider it
    thinks it will — a configuration that never set `LLM_PROVIDER` inherits
    the package default and answers every request from a local model on that
    pod, successfully, which is exactly why nothing downstream reports it.

!!! note "Startup health checks run concurrently"
    The lifespan's health checks (`run_startup_health_checks`) are three
    independent chains — PostgreSQL (warm and ping, RLS posture, schema
    revision), Redis (ping, then the eviction policy) and the LLM preflight —
    and run at once, so a degraded infrastructure costs the slowest timeout
    instead of the sum of all of them. Which failure ends the boot did not
    change: when several checks refuse to start, the one reported is always the
    one the old sequential order reported — RLS posture, then schema revision,
    then LLM preflight — whichever answered first, and a refusal cancels the
    lower-ranked probes still in flight
    (`baselith.core.api._probe_group.run_in_precedence`). The LLM preflight no
    longer imports the OpenAI SDK for a deployment that does not use it, and
    `sentry_sdk` is imported only when `SENTRY_DSN` is set: on an Ollama-style
    configuration this takes startup from ~310 ms to ~150 ms, ~900 modules and
    ~24 MB fewer per process (see
    [Performance › Startup cost](../advanced/performance.md#startup-cost)).

!!! note "Shutdown drains long-lived streams"
    At startup the application lifespan installs a drain hook in front of the
    server's SIGTERM/SIGINT handlers (`baselith.core.lifecycle.drain`). The first stop
    signal marks the process as draining before the server waits for open
    connections, so a stream that awaits `wait_for_drain()` — an SSE feed or
    WebSocket subscription that would otherwise stay open until the client
    leaves — ends cleanly instead of being cancelled at
    `--timeout-graceful-shutdown`. Clients should treat such an end as a cue
    to reconnect, which lands them on a pod that is still serving. See
    [Draining long-lived streams](../core-modules/lifecycle.md#draining-long-lived-streams).

!!! note "Startup heap is frozen"
    The same lifespan ends startup with `gc.collect()` + `gc.freeze()` and
    undoes it at shutdown, so full collections during request handling no
    longer re-walk the ~140k objects startup built (a 16ms gen-2 pause
    measured on the built app, 0ms after). See
    [Startup heap freeze](../advanced/runtime-tuning.md#startup-heap-freeze).

---

### `GET /status` - System Status

Returns synthetic counters, the active Qdrant collection, and the indexed
document count. Requires an **admin** API key or Bearer token of the
[platform tenant](../advanced/security.md#platform-tenant)
(`platform_admin`): an admin bound to another tenant gets `403` (`the
deployment status spans every tenant; it is limited to platform-level
credentials`). HTTP Basic credentials are rejected with `401`.

```bash
curl -H "X-API-Key: your-admin-api-key" http://localhost:8000/status
```

---

### `GET /metrics` - Prometheus Metrics

Exports metrics in Prometheus format. On a host with one-click updates on
(`UPDATE_APPLY_ENABLED`), every API worker also sweeps the run store once a
minute into the update run series (`baselith_update_run_total` and two
gauges, see
[Plugin Updates › Metric and alerts](../core-modules/plugin-updates.md#metric-and-alerts)):
the updater process itself is not scraped.

!!! warning "Authentication Required"
    Protected by HTTP Basic Auth while `METRICS_AUTH_REQUIRED=true` (the
    default), to prevent unauthorized scraping of system metrics. Set it to
    `false` only when the scrape endpoint is reachable solely from a trusted
    network.

Two credentials are accepted: the scrape-only pair `METRICS_USERNAME`
(default `metrics`) / `METRICS_PASSWORD` (default unset), which grants this
route and nothing else, and the admin pair. Give Prometheus the scrape-only
one. An empty or blank `METRICS_PASSWORD` is read as **unset**, never as an
empty password, so an uncommented `METRICS_PASSWORD=` template line does not
open the endpoint.

Both credentials share the **admin lockout**: the lockout is checked first,
keyed by `client_bucket(ip)`, and a wrong scrape guess falls through to the
admin check, which records the failure against the same bucket. A locked-out
source gets `429` even with the correct scrape password, so the `200`/`429`
split cannot confirm guesses. The payload is rendered in a worker thread
(`asyncio.to_thread`), so a scrape — including the per-scrape merge of every
worker's files under `PROMETHEUS_MULTIPROC_DIR` — never stalls the event loop.

```bash
curl -u metrics:"$METRICS_PASSWORD" http://localhost:8000/metrics
```

---

## Admin & Analytics

The admin surface is HTML + analytics JSON + the dead-letter queue, protected
by **HTTP Basic Auth** (`baselith/plugins/api_routers/routes/admin.py`). It is only mounted
when feedback is enabled (`ENABLE_FEEDBACK=true`, the default). The DLQ
endpoints under `/admin/dlq` are listed with the other
[feature-gated routers](#feature-gated-routers).

### `GET /admin` - Admin Dashboard

Serves the admin HTML page (`baselith/core/static/admin.html`). The page and every
call it makes use the same Basic credentials: it reads `/admin/data` and
`/admin/status` and triggers `/admin/reindex` — never the API-key routes
(`/status`, `/reindex`), which reject Basic credentials. The page's `POST` is
same-origin, which the [CSRF guard](../advanced/security.md#csrf-protection)
admits without an `ALLOW_ORIGINS` entry.

```bash
curl -u admin:password http://localhost:8000/admin
```

### `GET /admin/status` - Status for the dashboard

The [`GET /status`](#get-status---system-status) payload behind Basic Auth, so the
dashboard can read it with the credentials it already holds.

```bash
curl -u admin:password http://localhost:8000/admin/status
```

### `POST /admin/reindex` - Reindex from the dashboard

Schedules the same incremental reindex as [`POST /reindex`](#post-reindex)
(same `202` + `status_url`, same `409` while a job runs) behind Basic Auth; the
dashboard then refreshes `GET /admin/status` to follow it. It is a
state-changing request, so a browser `POST` from another site is refused by
the CSRF guard (`403`); a same-origin `POST` from the dashboard passes.

```bash
curl -u admin:password -X POST http://localhost:8000/admin/reindex
```

### `GET /admin/data` - Analytics JSON

Aggregated feedback analytics: totals, daily series, recent feedback, and the
most-cited queries/documents.

```bash
curl -u admin:password "http://localhost:8000/admin/data?days=30&recent_limit=20&top_limit=10"
```

| Query param    | Default | Range  | Description                          |
| -------------- | ------- | ------ | ------------------------------------ |
| `days`         | 30      | 1–365  | Analytics time window                |
| `recent_limit` | 20      | 1–100  | Number of recent feedback entries    |
| `top_limit`    | 10      | 1–50   | Max entries for popular queries/docs |

---

## Indexing

Document indexing lifecycle (`baselith/plugins/api_routers/routes/index.py`). The whole router
requires admin or job credentials of the
[platform tenant](../advanced/security.md#platform-tenant)
(`platform_admin_or_job`): there is one index for the deployment, so a credential
bound to another tenant gets `403` (`indexing spans every tenant; it is limited
to platform-level credentials`).

### `GET /index/status`

Current status of the background indexing engine — `running`, `mode`,
`error` (why the last run failed, or what it could not read or write),
`last_completed`, `last_new_documents` (files indexed by the last
finished run), `bootstrap_enabled` and a derived `state` (`running` /
`idle`). This is the `status_url` both triggers below point at.

Both triggers are **asynchronous**: they start the run in the background and
answer `202 Accepted` immediately, with the poll URL in the body
(`status_url`) and the `Location` header (under `/v1` unless
`API_V1_ENABLED=false`). They share one task slot, so a trigger while any
indexing run is in progress returns `409`.

### `POST /index/bootstrap`

Schedule a full or incremental bootstrap. Returns `202` with the bootstrapper
status plus `status: "scheduled"`, `mode` and `status_url`; `503` if
bootstrapping is disabled by config, `409` if an indexing job is already
running.

```bash
curl -X POST -H "X-API-Key: your-admin-or-job-api-key" \
  "http://localhost:8000/index/bootstrap?force_full=true"
```

### `POST /reindex`

Incremental reindex of local documents, run in the background (it used to
run inside the request, holding a worker slot — and racing proxy timeouts —
for the whole pass). Works even when `INDEX_BOOTSTRAP_ENABLED` is off.

```bash
curl -X POST -H "X-API-Key: $BASELITH_API_KEY" http://localhost:8000/v1/reindex
# 202 → {"status": "scheduled", "mode": "incremental", "status_url": "/v1/index/status"}
#       Location: /v1/index/status
```

Poll `status_url` until `running` is `false`; `last_new_documents` then holds
the count the old synchronous response returned as `new_files_indexed`.

---

## Feedback

Recorded when `ENABLE_FEEDBACK` is set (`baselith/plugins/api_routers/routes/feedback.py`).

### `POST /feedback`

Record positive/negative feedback for a generated answer. Requires a user
token (`require_user`). Accepts a `FeedbackRequest` body (`query`, `answer`,
`feedback` = `positive`|`negative`, optional `conversation_id`, `sources`,
`comment`).

`sources` is bounded, on the typed branch and on the legacy fallback branch
alike (a payload the model refuses, which the route otherwise still accepts with
its text capped): **at most 50 references**, each within its per-field limits —
`document_id` and `origin` 256 characters, `title` 512, `url`, `path` and any
other text field 2048, and a free-form object at most 32 fields with names of at
most 128 characters. Anything over a limit is a `422` whose `errors` name the
limit, never the content; a conforming payload is unchanged. The bound matters
because each distinct `document_id` becomes a graph write
(`GRAPH_DB_ENABLED`), and those run with a bounded concurrency (8 at a time, the
module constant `baselith.core.db.feedback.GRAPH_FEEDBACK_CONCURRENCY`, not an
environment variable) so a request cannot flood the process's thread pool. The `422` of this route no longer echoes the submitted values
(`input`, `ctx`, `url` are omitted from each error).

### `GET /feedbacks`

List recorded feedback entries for the caller's tenant, newest first.
Requires admin (`require_admin`). Optional `feedback` filter
(`positive`|`negative`) and `limit` (default 50, max 200) — the listing is
always bounded, an omitted `limit` returns the default page.

---

## Plugin Management API

Hot-reload and lifecycle management for plugins (`baselith/core/plugins/api.py`),
mounted under the `/api/plugins` prefix. The whole router requires an admin of
the [platform tenant](../advanced/security.md#platform-tenant)
(`platform_admin`): plugins are shared by every tenant, so an admin token bound to
another tenant gets `403` (`plugin management spans every tenant; it is limited
to platform-level credentials`) on every route below.

| Method & path                              | Description                                  |
| ------------------------------------------ | -------------------------------------------- |
| `GET /api/plugins/`                        | List all plugins with state and metadata     |
| `GET /api/plugins/{name}`                  | Detailed info for a single plugin            |
| `POST /api/plugins/{name}/enable`          | Enable a disabled plugin (optional config)   |
| `POST /api/plugins/{name}/disable`         | Disable an active plugin; its routes answer `503` |
| `POST /api/plugins/{name}/reload`          | Hot-reload a plugin (optional new config)    |
| `POST /api/plugins/reload-all`             | Reload all active plugins                     |
| `GET /api/plugins/status/overview`         | Lifecycle summary + dependency graph          |
| `GET /api/plugins/{name}/dependents`       | Plugins depending on this one                 |
| `GET /api/plugins/metrics/{name}`          | Metrics for one plugin                        |
| `GET /api/plugins/metrics/all`             | Metrics for all tracked plugins               |
| `GET /api/plugins/metrics/system/overview` | System-wide aggregated metrics                |
| `GET /api/plugins/metrics/system/performance` | Load/reload/error-rate summary             |
| `DELETE /api/plugins/metrics/{name}`       | Reset metrics for one plugin                  |
| `DELETE /api/plugins/metrics/system/reset` | Reset all plugin metrics                      |

The body of `enable` and `reload` is optional. Without a `config` in it, the plugin
gets its block in `configs/plugins.yaml`, read again at that moment; `reload-all`
does the same for every plugin. A `config` in the body replaces the block, `{}`
included.

`enable`, `disable` and `reload` answer `200` with `success`, `message`,
`plugin_name`, `state` and `restart_required`:

```json
{
  "success": true,
  "message": "Plugin 'weather-agent' reloaded; its routes still run the code loaded before the reload until the process restarts",
  "plugin_name": "weather-agent",
  "state": "active",
  "restart_required": true
}
```

`restart_required` is `true` when part of the plugin follows only after a restart of
the process: its routes after a reload, or app middleware that could not be added on
enable or removed on disable. `reload-all` lists those plugins in a
`restart_required` array beside `results` and `summary`, and the two `GET` routes
report the flag per plugin.

The lifecycle metadata of a plugin (`metadata` in the list, `lifecycle_metadata` in the
detail) carries `error` when its state is `failed`, and `gate_violations` when it does
not satisfy a [load-time gate](../core-modules/plugins.md#load-time-admission-gates).

!!! note "Reload is REST-only"
    Hot-reload is exposed via this REST API only; there is **no**
    `reload` subcommand under `baselith plugin`.

!!! note "Enabling a plugin that was disabled at boot"
    `POST /api/plugins/{name}/enable` also runs the plugin's
    `setup_app_middleware` hook, once per plugin class, so a plugin skipped at
    boot gets its SPA mount on enable. Middleware cannot join an already
    started stack: a hook that calls `app.add_middleware(...)` logs a
    restart-required warning and the response carries
    `restart_required: true`. The enable is not persisted to
    `configs/plugins.yaml`, so restarting alone does not finish it: set
    `enabled: true` for the plugin in the plugin config, then restart. See
    [Plugins › App-Level Middleware](../core-modules/plugins.md#app-level-middleware).

!!! note "Enabling a plugin whose dependency is not enabled"
    The enable step checks the plugin's `plugin_dependencies`: one that is not
    loaded refuses the enable. Under `BASELITH_ENFORCE_PLUGIN_COMPAT=false` a
    dependency the operator did not enable at all is skipped with a warning
    instead (never loaded); an enabled one that is not loaded or not active
    still refuses it. See
    [Lazy loading › Plugin activation at startup](../advanced/lazy-loading.md#plugin-activation-at-startup).

### Plugin update checks (`/api/plugins/updates`)

Served by `baselith/core/plugin_updates/api.py`, admin-only, and registered before the
plugin-management router so `/{name}` does not capture `/updates`.

| Method & path                         | Description                                                          |
| ------------------------------------- | -------------------------------------------------------------------- |
| `GET /api/plugins/updates`            | `{"enabled": bool, "report": ...}` — last saved report, no network   |
| `POST /api/plugins/updates/check`     | Run a check now; `503` when updates are not configured. Within 60 s of the worker's last check the cached report is returned |

The report shape, refusal reasons and trust model are described in
[Plugin Updates](../core-modules/plugin-updates.md#api).

### `GET /api/plugins/frontend-manifest`

Returns the manifest of all plugin frontend assets for UI injection. Defined
directly on the app (`baselith/core/api/factory.py`), not on the plugin-management
router, and gated by `require_user` (any authenticated role) rather than
admin-only.

---

## Backstage Integration

Software-catalog export endpoints (`baselith/core/plugins/exporters/router.py`), mounted
under `/api/backstage`. All endpoints require admin or job credentials.

| Method & path                                       | Description                                   |
| --------------------------------------------------- | --------------------------------------------- |
| `GET /api/backstage/entities`                       | Full Entity Provider payload (all plugins)    |
| `GET /api/backstage/entities/{plugin_name}`         | catalog-info entity for one plugin            |
| `GET /api/backstage/entities/{plugin_name}/patterns` | Detected Agentic Design Pattern labels       |
| `GET /api/backstage/health`                         | Backstage exporter health                     |
| `GET /api/backstage/software-template.yaml`         | Backstage scaffolder Software Template        |
| `GET /api/backstage/publish-template.yaml`          | Backstage publish template                    |
| `POST /api/backstage/publish`                       | Submit a plugin bundle to the marketplace hub |

---

## A2A Discovery

Agent-to-agent discovery card (`baselith/core/a2a/router.py`), advertising this
instance's capabilities. No authentication required. The default app mounts
the card only, not the A2A JSON-RPC endpoint, so the card advertises
`streaming: false`.

| Method & path                       | Description                                        |
| ----------------------------------- | -------------------------------------------------- |
| `GET /.well-known/agent-card.json`  | A2A 0.3.0 agent-card discovery (canonical path)     |
| `GET /.well-known/agent.json`       | Pre-0.3.0 alias, identical body                     |
| `GET /a2a/agent-card`               | Alias for the agent card                            |

---

## Tenant Administration

Multi-tenant management (`baselith/plugins/api_routers/routes/tenant.py`), mounted under the
`/admin/tenants` prefix and protected by **HTTP Basic Auth**
(`verify_credentials`).

| Method & path           | Description           |
| ----------------------- | --------------------- |
| `GET /admin/tenants`    | List tenants, newest first (`limit` 1–500, default 100; `offset`) |
| `POST /admin/tenants`   | Create a tenant (`201`) |

---

## Prompt Catalog Administration

Durable prompt-version and label management
(`baselith/plugins/api_routers/routes/prompts.py`), mounted under the `/prompts` prefix and
protected by **HTTP Basic Auth** (`verify_credentials`). Reads always serve
the local registry; the write endpoints require the durable prompt-sync
backend (`BASELITH_PROMPT_SYNC=postgres`) and answer **503** without it, so a
promotion can never silently stay replica-local.

| Method & path | Description |
| ------------- | ----------- |
| `GET /prompts` | List prompts with their versions and labels |
| `POST /prompts/{name}/versions` | Register + persist a new version (`201`) |
| `POST /prompts/{name}/labels/{label}` | Promote a label to an existing version (`404` unknown version) |

See
[Prompt Registry › Durable catalog](../core-modules/prompts.md#durable-catalog-and-cross-replica-sync)
for the write-through semantics and the cross-replica refresh model.

---

## Console

The admin console (`baselith/plugins/api_routers/routes/console.py`) is served at `GET /console`
and `GET /console/{path}`, returning `baselith/core/static/frontend/index.html`. The
shipped console is a self-contained, dependency-free page (`index.html` +
`console.css` + `console.js`) served same-origin under `/static/frontend/`, so
it satisfies the strict runtime CSP without any external CDN or build step. It
provides a streaming chat client (`/chat/stream` with `/chat` fallback), a live
`/health` badge, a `/status` panel, and an API-key field stored in
`localStorage` and sent as `X-API-Key`. Static assets are mounted under
`/static`.

---

## Plugin Endpoints

Each plugin can register its own routers. Custom plugins typically expose their
endpoints under a plugin-specific prefix; consult each plugin's documentation
for the exact routes. Files a plugin serves with a content digest in their name are
cached by the browser for a year, see
[Browser caching](../plugins/frontend-integration.md#browser-caching).

The framework's own `api_routers` plugin also mounts, at application startup,
the [prompt-catalog admin API](#prompt-catalog-administration) (`/prompts`),
the [WebSocket chat channel](#websocket-chat-ws-v1chatws) (`/v1/chat/ws`), the
async agent runs (`POST /agent/async`, `GET /agent/status/{task_id}`), the
[owner's run routes](#stop-or-follow-your-own-run) (`/agent/runs/{run_id}`) and the
feature-gated routers below, each under `/v1` and, deprecated, unprefixed. They are
registered at lifespan, so `baselith docs generate` misses them;
`scripts/export_openapi.py` mounts them explicitly and the committed
`sdk/openapi.json` therefore includes them (see
[Client SDKs › OpenAPI schema](sdk.md#openapi-schema)).

These routes exist only while the `api_routers` plugin is active. A non-empty
`configs/plugins.yaml` loads only the plugins it lists, so the shipped file
carries an `api_routers` entry (`enabled: true`); a custom config file that
omits it leaves these routers unmounted (the table rows marked "mounted by
`create_app()`" are unaffected). See
[Plugin Activation at Startup](../advanced/lazy-loading.md#plugin-activation-at-startup).

### Feature-gated routers

| Routes | Auth | Gate |
| ------ | ---- | ---- |
| `GET`/`DELETE /admin/dlq`, `GET`/`DELETE /admin/dlq/{job_id}`, `POST /admin/dlq/{job_id}/replay` — list (`limit`/`offset`), inspect, purge, re-enqueue — [Task Queue › DLQ](../core-modules/task-queue.md#dead-letter-queue-dlq) | HTTP Basic (`verify_credentials`) | `ENABLE_FEEDBACK=true` (default); mounted by `create_app()` |
| `POST`/`GET /webhooks`, `DELETE /webhooks/{endpoint_id}`, `GET /webhooks/deliveries`, `POST /webhooks/deliveries/{delivery_id}/replay` — [Webhooks › Management API](../core-modules/webhooks.md#management-api) | API key / Bearer (`require_user`) + `webhooks:read` / `webhooks:write` scope | `WEBHOOKS_ENABLED=true` |
| `GET /privacy/providers`, `POST /privacy/export`, `POST /privacy/erase`, `POST /privacy/retention/sweep` (`202`) — [Privacy › Admin API](../core-modules/privacy.md#admin-api) | API key / Bearer (`require_user`) + `privacy:manage` scope | `PRIVACY_ENABLED=true` |
| `/compliance/*` — systems, summary, pending registration, automated decisions, profile, audit — [Compliance › Admin API](../core-modules/compliance.md#admin-api) | API key / Bearer (`require_user`) + `compliance:manage` scope, on a credential of the platform tenant (`default`): the registers are deployment-wide, so one bound to another tenant gets `403` whatever its scopes | `COMPLIANCE_ENABLED=true` |
| `GET /runs`, `GET /runs/{run_id}`, `GET /runs/{run_id}/history`, `GET /runs/{run_id}/history/{version}`, `GET /runs/{run_id}/events` (SSE), `POST /runs/{run_id}/fork`, `POST /runs/{run_id}/cancel` — [Orchestration › Durable checkpointing](../core-modules/orchestration.md#durable-checkpointing-resume) | HTTP Basic (`verify_credentials`) | `ORCHESTRATOR_CHECKPOINT_ENABLED=true` (default) |
| `GET /agent/runs/{run_id}/events` (SSE), `POST /agent/runs/{run_id}/cancel`, `POST /agent/runs/{run_id}/messages` — [Stop or follow your own run](#stop-or-follow-your-own-run), [Correct a run while it works](#correct-a-run-while-it-works) | API key / Bearer (`require_user`), scope `chat:read` / `chat:write`, only for a run the caller started | `ORCHESTRATOR_CHECKPOINT_ENABLED=true` (default) |
| `POST`/`GET /run-stops`, `DELETE /run-stops/{stop_id}` — [Stop runs without their ids](#stop-runs-without-their-ids) | API key / Bearer with the `admin` role (`require_admin`); beyond the caller's own tenant, only on a credential of the platform tenant (`default`) | none; answers `409` `stop_channel_off` without `BASELITH_RUN_EVENTS_BRIDGE=redis` |
| `GET /approvals`, `POST /approvals/{run_id}/decision`, `POST /approvals/{run_id}/resume` — [Orchestration › Durable approvals](../core-modules/orchestration.md#durable-human-in-the-loop-approvals-pause-decide-resume) | HTTP Basic (`verify_credentials`) | `ORCHESTRATOR_CHECKPOINT_ENABLED=true` (default) |
| `GET /workflows`, `POST /workflows/validate`, `POST /workflows/generate`, `GET`/`PUT`/`DELETE /workflows/{id}`, `POST /workflows/{id}/run`, `GET /workflows/runs`, `GET /workflows/runs/{run_id}`, `POST /workflows/runs/{run_id}/resume` — [Workflow Catalog & API](../core-modules/workflow-catalog.md#http-api) | HTTP Basic (`verify_credentials`) | `WORKFLOWS_ENABLED=true` |
| `POST /workflows/{id}/trigger` — signed inbound webhook, `X-Baselith-Signature` with a per-workflow derived key — [Workflow Catalog & API › Inbound trigger](../core-modules/workflow-catalog.md#inbound-trigger) | HMAC signature (no Basic Auth); answers `503` without `WORKFLOWS_TRIGGER_SECRET` | `WORKFLOWS_ENABLED=true` |
| `POST /knowledge/documents`, `POST /knowledge/documents/upload`, `DELETE /knowledge/documents/{document_id}`, `POST /knowledge/search` — [Knowledge API](../core-modules/knowledge-api.md) | API key / Bearer (`require_user`) + `knowledge:read` / `knowledge:write` scope | `KNOWLEDGE_API_ENABLED=true` |
| `GET /memories`, `DELETE /memories`, `DELETE /memories/{id}`, `PUT /memories/settings` — [User Memories](../core-modules/user-memories.md#what-the-user-can-do) | API key / Bearer (`require_user`) + `memory:read` / `memory:write` scope; the caller must be a person, an API key gets `403` | `USER_MEMORY_ENABLED=true` |
| `GET`/`PUT /admin/tenants/{tenant_id}/user-memory` — [User Memories › Turning it on](../core-modules/user-memories.md#turning-it-on) | HTTP Basic (`verify_credentials`) | `USER_MEMORY_ENABLED=true` |
| `POST /mcp` (JSON-RPC), `DELETE /mcp` (end session), `GET /mcp` (answers `405`) — path from `MCP_HTTP_PATH` (default `/mcp`) — [MCP › Over Streamable HTTP](../core-modules/mcp.md#over-streamable-http) | `Authorization` header (Bearer or `ApiKey`) + `mcp:invoke` scope while `MCP_HTTP_REQUIRE_AUTH=true` (default) | `MCP_HTTP_TRANSPORT_ENABLED=true`; mounted by `create_app()` |

Ops note: when running more than one replica, set
`BASELITH_RUN_EVENTS_BRIDGE=redis` so the `GET /runs/{run_id}/events` SSE feed
can be served by **any** replica, not only the one executing the run — see
[cross-replica delivery](../core-modules/orchestration.md#cross-replica-delivery-the-redis-bridge).
The same bridge carries `POST /runs/{run_id}/cancel` and
`POST /agent/runs/{run_id}/messages` to the process that executes the run; without it a run executing elsewhere answers `409`.
Set it on the queue workers as well. The Helm chart and the Compose stacks do both.

**Run events and cancel.** `GET /runs/{run_id}/events` can be opened at any
time: an unknown run answers `404`; a run that already completed, failed
(a cancelled one reads `error: cancelled`) or paused for approval answers with
its outcome as one frame (`final`, `error` or `human`, id
`synthetic:<run_id>:<status>`, `replayed_from_checkpoint: true`) and the stream
ends; a running one is tailed live. With the bridge on, the feed opens with the
progress frames that follow `Last-Event-ID`, or with all those kept (24 hours
after the run's last event, `BASELITH_RUN_EVENTS_LOG_TTL_SECONDS`) when the header
is absent or names an unknown event; without it the header is accepted and
ignored. See
[Catching up](../core-modules/orchestration.md#structured-run-event-streaming-astream-events-equivalent).
`POST /runs/{run_id}/cancel` takes an optional `{"reason": "…"}` and answers
`200` `{"run_id", "status": "cancelled" | "already_finished", "delivered": null}`,
`202` `{"status": "cancel_requested", "delivered": "local" | "broadcast"}`,
`404`, `409` (`run_executing_elsewhere`, `run_changed`) or `503` while the
server is draining. `broadcast` means that the process executing the run confirmed
the cancel; `run_executing_elsewhere` that none did within about three seconds. It is idempotent and audited as `run.cancel` — see
[Cancelling a live run](../core-modules/orchestration.md#cancelling-a-live-run).

### Stop runs without their ids

For an administrator who has to stop everything, a tenant or an agent, now and until
further notice:

```bash
curl -X POST http://localhost:8000/v1/run-stops -H "X-API-Key: $ADMIN_KEY" \
  -H "Content-Type: application/json" \
  -d '{"scope": "agent", "agent": "invoicing", "reason": "wrong amounts"}'
# 200 {"stop_id": "5b1c…", "tenant_id": null, "agent": "invoicing", …, "confirmed_processes": 4}

curl http://localhost:8000/v1/run-stops -H "X-API-Key: $ADMIN_KEY"
curl -X DELETE http://localhost:8000/v1/run-stops/5b1c… -H "X-API-Key: $ADMIN_KEY"
```

| `scope` | Stops | Other fields |
| --- | --- | --- |
| `global` | every run | none |
| `tenant` | the runs of one tenant | `tenant_id`, yours when omitted |
| `agent` | the runs in which one agent works | `agent`: its intent, plugin or agent name. `tenant_id`: only that tenant's |

An administrator of the platform tenant may stop anything. One of any other tenant
may stop only that tenant's runs, whatever the scope: `global` or another `tenant_id`
is `403`, and a stop that is not about their tenant is neither listed nor lifted
(`404`). A stop the platform set for their tenant is listed with
`set_by_platform: true` and no reason or author, and lifting it is `403`. Their own
stop of the same scope does not replace it: both hold, and lifting one leaves the
other. The platform may lift either.

Runs that are executing end as [a cancelled run](../core-modules/orchestration.md#cancelling-a-live-run)
does. A run that starts under the stop ends the same way, and so does a paused one
that is resumed. Lifting the stop lets new runs start; the ones it ended stay ended.

| Answer | Meaning |
| --- | --- |
| `200` | every process on the channel confirmed, and no run in scope is left in one that did not |
| `409` `stop_not_confirmed` | the stop **is in force**, but not everybody confirmed it: the message counts the processes and names the runs that may go on. Send the request again to check again |
| `409` `stop_channel_off` | nothing changed: the Redis bridge is off on this server |
| `503` `stop_store_unavailable` | Redis could not be read or written; list the stops before relying on one |

What a confirmation can and cannot tell, and what happens when Redis is down, is in
[Stopping everything, a tenant or an agent](../core-modules/orchestration.md#stopping-everything-a-tenant-or-an-agent).
Each change is audited as `run.stop`.

---

## Response Codes

| Code  | Meaning               | When                                |
| ----- | --------------------- | ----------------------------------- |
| `200` | OK                    | Request completed successfully      |
| `201` | Created               | Resource created (`POST /admin/tenants`, `POST /prompts/{name}/versions`, `POST /webhooks`) |
| `202` | Accepted              | Work enqueued (`POST /agent/async`, `POST /privacy/retention/sweep`) a stop signalled to a live run (`POST /runs/{run_id}/cancel`, `POST /agent/runs/{run_id}/cancel`) or a message stored with a run (`POST /agent/runs/{run_id}/messages`) |
| `400` | Bad Request           | Invalid parameters                  |
| `401` | Unauthorized          | Missing or invalid API Key          |
| `403` | Forbidden             | Insufficient permissions            |
| `404` | Not Found             | Endpoint or resource not found      |
| `409` | Conflict              | Duplicate resource or a job already running |
| `422` | Unprocessable Entity  | Request validation failed (`code: validation_error`) |
| `429` | Too Many Requests     | Rate limit exceeded                 |
| `500` | Internal Server Error | Server error; also `POST /privacy/retention/sweep` when a provider could not purge (`code: retention_sweep_failed`) |
| `503` | Service Unavailable   | System temporarily unavailable      |

---

## Errors

Every error body is an RFC 9457 problem document — see
[Error Envelope](#error-envelope) for the members and the stable `code`
table. A request-validation failure, for example:

```json
{
  "type": "urn:baselith:error:validation_error",
  "title": "Unprocessable Entity",
  "status": 422,
  "detail": "Request validation failed.",
  "instance": "/chat",
  "code": "validation_error",
  "request_id": "…",
  "error_type": "RequestValidationError",
  "errors": [
    { "type": "missing", "loc": ["body", "query"], "msg": "Field required" }
  ]
}
```

Branch on `code`, not on `detail`: the human-readable text may change, the
code is the stable contract.

---

## Rate Limiting

Rate limits are enforced per authenticated identity by the `require_*`
dependencies (`baselith/core/middleware/rate_limiter.py`): a Redis-backed sliding window
of `RATE_LIMIT_WINDOW_SECONDS` (default `60`), with an in-memory fallback
(capped at 10 000 keys) when Redis is unavailable. With `AUTH_REQUIRED=false`
and no API keys configured, anonymous traffic on user routes is metered per
client address with the same limit — an IPv4 address as-is, an IPv6 address
by its /64, so rotating through one prefix buys no extra budget.

| Setting | Default | Applies to |
| ------- | ------- | ---------- |
| `RATE_LIMIT_USER_PER_MINUTE` | `60` | `require_user` routes (chat, feedback, webhooks, …) |
| `RATE_LIMIT_ADMIN_PER_MINUTE` | `120` | `require_admin` routes |
| `RATE_LIMIT_JOB_PER_MINUTE` | unset — falls back to the admin limit | `require_admin_or_job` routes (indexing, Backstage) |
| `AUTH_FAILURE_LIMIT_PER_MINUTE` | `20` | Failed authentication attempts **per source IP** on every `require_*` route (successful auth never counts) |
| `RATE_LIMIT_FAIL_MODE` | unset — `closed` in production with a Redis cache backend, else `open` | Redis unreachable: `open` degrades to a per-process window, `closed` answers `503` |

There is no hourly budget; persistent per-window budgets are the separate
[usage quotas](#usage-quotas) feature.

A throttled request gets **429** with code `rate_limited`, `Retry-After` and
the `RateLimit-Limit` / `RateLimit-Remaining` / `RateLimit-Reset` trio.
Successful responses carry no rate-limit headers, so there is no way to read
the remaining budget ahead of a `429`:

```http
HTTP/1.1 429 Too Many Requests
Content-Type: application/problem+json
Retry-After: 42
RateLimit-Limit: 60
RateLimit-Remaining: 0
RateLimit-Reset: 42
```

`Retry-After` is the authoritative signal: it is the number of seconds until
one more request fits, and the one both SDKs honour. The `RateLimit-*` trio
uses the field names of the early revisions of the IETF *RateLimit header
fields for HTTP* draft (`draft-ietf-httpapi-ratelimit-headers`, before
revision 07). Later revisions replaced them with the structured `RateLimit`
and `RateLimit-Policy` fields, which are not sent, so a client should not
parse `RateLimit-*` as the current draft's syntax. They are CORS-exposed (see
[Browser clients](#browser-clients-cors)), so a browser client can read them on the `429`.

All limits live in `SecurityConfig` (`baselith/core/config/security.py`).

---

## Complete Examples

### Simple Chat

```python
import requests

response = requests.post(
    "http://localhost:8000/chat",
    headers={"X-API-Key": "your-api-key"},
    json={
        "query": "Hello, how are you?",
        "conversation_id": "user123"
    }
)

data = response.json()
print(data["answer"])
```

---

### SSE Streaming

```python
import requests

response = requests.post(
    "http://localhost:8000/chat/stream",
    headers={"X-API-Key": "your-api-key"},
    json={"query": "Tell me a story"},
    stream=True,
)

event = ""
for line in response.iter_lines(decode_unicode=True):
    if line is None or line == "":
        event = ""                      # blank line terminates the event
    elif line.startswith("event: "):
        event = line[len("event: "):]
    elif line.startswith("data: "):
        data = line[len("data: "):]
        if event == "done":
            break
        if event == "error":
            raise RuntimeError(data)
        print(data, end="", flush=True)
```

---

## Worker boot report

When `UPDATE_APPLY_ENABLED=true`, each API worker writes a small report of the
plugins it loaded (`boot/<pid>.json` under the update state directory) at the
end of its startup, so the plugin updater can confirm a restart. The hook never
delays or fails the boot: errors are logged and swallowed. See
[Plugin updates](../core-modules/plugin-updates.md#boot-report).

## Interactive Documentation

Access interactive Swagger/OpenAPI documentation:

- **Swagger UI**: `http://localhost:8000/docs`
- **ReDoc**: `http://localhost:8000/redoc`
- **OpenAPI JSON**: `http://localhost:8000/openapi.json`

From here you can test endpoints directly from the browser.

**Typed responses.** The public routes declare Pydantic response models, so
the OpenAPI document carries a typed 2xx schema rather than a bare object:
chat (`POST /chat` → `ChatResponse`), feedback, async runs (submit and
status), indexing (status and the two `202` triggers), the prompt catalog,
privacy (providers, export, erasure, retention sweep), tenants, approvals
(list, decision, resume), runs (history, state, fork) and webhooks (CRUD,
deliveries, replay). The models live in `baselith/plugins/api_routers/schemas.py` and
describe the existing payloads without changing them: open-ended payloads
(task-tracker records, index status, run state) allow extra keys, and keys
that are only sometimes present (a feedback `comment`, a task `result`) stay
absent rather than appearing as `null`. Open values — a run state's `answer`,
`budget`, `steps` and `plugin_data`, a resumed run's `result`, the export
bundle's `data` — are encoded with `jsonable_encoder` before the model sees
them, so they keep their pre-model spelling (`Decimal` as a number, a UTC
`datetime` as `+00:00`, an arbitrary object as its attribute dict) instead of
pydantic's (`"1.5"`, `Z`, or a 500 on an unserializable object). The same operations document their
error statuses as `ProblemDetails` under `application/problem+json` (see
[Error Envelope](#error-envelope)). Operation ids follow the
[versioning rule](#api-versioning): `{tag}_{handler}` under `/v1`, the
path-derived id on the deprecated unprefixed copy, so the two never collide.

!!! warning "Disabled in production — and when the environment is undeclared"
    `create_app()` turns all three endpoints **off** when the runtime
    environment resolves to production, and also when `AUTH_REQUIRED` is on
    but neither `APP_ENV` nor `ENVIRONMENT` is declared. That undeclared shape
    now arms the full assumed-production posture — `is_production_env()`
    returns `True` for *every* production gate (plugin signature enforcement,
    unsigned-A2A rejection, the A2A SSRF deny), not just `/docs` — and logs a
    warning at startup. Declare a known environment (e.g.
    `APP_ENV=development`) to opt out locally, or force the docs explicitly
    with `DOCS_ENABLED=true`.

---

## Best Practices

!!! tip "Use conversation_id"
    Always pass the same `conversation_id` to maintain conversational context across multiple requests. `ChatRequest` rejects unknown fields, so a `session_id` key is answered with `422`.

!!! tip "Handle Rate Limiting"
    Implement retry with exponential backoff when receiving 429.

!!! warning "Secure API Keys"
    Don't commit API keys in code. Use environment variables.

!!! tip "Streaming for UX"
    Use `/chat/stream` for long responses to improve user experience.

!!! note "Shutdown of the inference bridge"
    The application lifespan closes the synchronous inference bridge
    (`baselith.core.services.inference`) at shutdown, after plugins and lazy services
    have stopped. See [Inference Services](../advanced/inference-services.md).
