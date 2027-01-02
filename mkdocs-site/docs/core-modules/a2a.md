---
title: A2A Protocol
description: Agent-to-Agent protocol for inter-agent communication
---

The `baselith/core/a2a` module implements the **Agent-to-Agent Protocol** (Google A2A
specification), enabling standardized JSON-RPC 2.0 communication between
agents, plus an agent-discovery service and the A2UI blueprint schema.

---

## Structure

```text
baselith/core/a2a/
├── __init__.py
├── agent_card.py    # AgentCard, AgentSkill, AgentCapabilities, AgentCapability
├── discovery.py     # AgentDiscovery, AgentRegistration
├── types.py         # Message, Task, Artifact, Part variants, TaskState/TaskStatus
├── protocol.py      # JSON-RPC types, A2ARequest/A2AResponse, A2AMethod, ErrorCode
├── client.py        # A2AClient, A2AClientConfig, A2AClientPool
├── server.py        # A2AServer, EchoA2AServer, TaskStore, InMemoryTaskStore
├── task_orphans.py  # Orphaned-task detection: lazy check on poll + sweep_orphaned_tasks
├── task_store_postgres.py  # PostgresTaskStore (durable, tenant-scoped JSONB rows)
├── task_streams.py  # message/stream + tasks/resubscribe stream handlers, push-notification answers
├── router.py        # create_wellknown_router, create_a2a_router, create_standalone_app
├── security.py      # HMAC request signing (BASELITH_A2A_SHARED_SECRET)
├── guards.py        # Per-IP rate limit + request-body cap on the JSON-RPC endpoint
└── a2ui.py          # A2UIBlueprint, validate_blueprint (Agent-to-UI schema)
```

---

## Agent Card

Every agent describes its identity and capabilities via an **Agent Card**.
`AgentCard` is a `@dataclass`; the only required fields are `name` and
`description`. Transport over the wire happens through the discovery service
and the well-known endpoint — the card itself has no `publish()` method.

```python
from baselith.core.a2a import AgentCard, AgentCapabilities, AgentSkill

card = AgentCard(
    name="Data Analyzer",
    description="Analyzes data and generates insights",
    version="1.0.0",
    url="http://localhost:8001/a2a",          # base URL for A2A communication
    agentCapabilities=AgentCapabilities(streaming=True),
    skills=[
        AgentSkill(
            id="data_analysis",
            name="Data Analysis",
            description="Compute summary statistics and correlations",
            tags=["analytics"],
            examples=["analyze this CSV"],
        )
    ],
    metadata={
        "max_file_size_mb": 100,
        "supported_formats": ["csv", "json", "parquet"],
    },
)

# Convenience helpers for mutating skills/capabilities:
card.add_skill("visualization", "Visualization", "Render charts")
print(card.has_skill("visualization"))  # True
payload = card.to_dict()                 # JSON-serializable agent card
```

!!! note "`url` vs `endpoint`"
    `endpoint` is a legacy alias for `url`. `__post_init__` keeps the two in
    sync, so setting either one populates the other. There is **no**
    `agent_id` field.

`AgentCapability` (legacy `name`/`description`/`input_schema`/`output_schema`)
remains available via `card.capabilities` and `card.add_capability(...)` for
backward compatibility; new code should prefer `AgentSkill` and
`AgentCapabilities`.

### Transport and authentication on the card

Without these, a peer has to guess how to reach the agent and how to authenticate
to it — which in practice means trying unsigned and being refused. A2A 0.3.0 puts
all three on the card, and every one is overridable per deployment:

| Field | Default | Meaning |
|---|---|---|
| `preferredTransport` | `"JSONRPC"` | Transport a peer should try first. |
| `securitySchemes` | `{"hmacSignature": {...}}` | OpenAPI 3 `SecurityScheme` objects. The default declares `apiKey` in header `X-A2A-Signature`, with a description naming the companion `X-A2A-Timestamp` / `X-A2A-Nonce` / `X-A2A-Peer` headers that the signature covers — see [Request signing (HMAC)](#request-signing-hmac). |
| `security` | `[{"hmacSignature": []}]` | Which of those schemes a peer must satisfy. |

Build the defaults directly with `default_security_schemes()` and
`default_security()` from `baselith.core.a2a.agent_card`, or replace them when a
deployment fronts the agent with OAuth or mTLS.

!!! warning "`protocols` is deprecated and no longer emitted"
    The pre-0.3.0 `protocols` list was never in the spec, and a conformant peer
    validating the card against the 0.3.0 schema rejects unknown members — so
    `to_dict()` drops it. The dataclass field and the `from_dict()` reading stay
    for backward compatibility; it duplicated what `preferredTransport` now says
    properly. `AgentDiscovery.find_by_protocol()` matches `protocols` **or**
    `preferredTransport`, case-insensitively, so a card minted from a conformant
    0.3.0 peer is still findable.

---

## Discovery

`AgentDiscovery` is an **in-process, synchronous** registry keyed by agent
name, with health tracking. None of its methods are coroutines.

```python
from baselith.core.a2a import AgentDiscovery

discovery = AgentDiscovery(stale_threshold=300.0)  # seconds before stale

discovery.register(card)

# Find agents by legacy capability name (matches AgentCard.capabilities)
analysts = discovery.find_by_capability("data_analysis", healthy_only=True)

# Find agents by supported protocol. Matches the deprecated AgentCard.protocols
# OR AgentCard.preferredTransport, case-insensitively — a card minted from a
# conformant 0.3.0 peer carries only the latter.
rpc_agents = discovery.find_by_protocol("jsonrpc")

# Look up a single card by name
agent = discovery.get("Data Analyzer")

# Health tracking
discovery.heartbeat("Data Analyzer")     # refresh last-seen, mark healthy
discovery.record_failure("Data Analyzer")  # 3 failures -> is_healthy = False

# Enumeration
names = discovery.list_all()             # -> list[str] of agent names
healthy = discovery.list_healthy()       # -> list[str]
cards = discovery.get_all_cards(healthy_only=True)  # -> list[AgentCard]

# Maintenance
discovery.cleanup_stale()                # remove agents past stale_threshold
stats = discovery.get_stats()            # {total_agents, healthy_agents, ...}
```

!!! warning "No async / no `find_by_name` / no `mark_unhealthy`"
    There is no `find()`, `find_by_name()`, `mark_unhealthy()`, or async
    variant. Health degrades automatically after three `record_failure`
    calls; `heartbeat` restores it. `list_all()` returns **names**, not
    cards — use `get_all_cards()` for `AgentCard` objects.

### Well-known discovery endpoint

Per A2A 0.3.0, an agent advertises its card at `/.well-known/agent-card.json`.
The main BaselithCore app mounts this automatically — `baselith.core.api.factory`
builds the card from app config plus the framework version and includes
`create_wellknown_router(...)` — so peer agents can discover this instance
without bespoke integration:

```bash
curl http://localhost:8000/.well-known/agent-card.json
# { "name": "Baselith-Core", "version": "0.11.x",
#   "protocolVersion": "0.3.0", "preferredTransport": "JSONRPC",
#   "capabilities": { "streaming": false, ... }, ... }
```

| Path | Role | Constant |
|---|---|---|
| `/.well-known/agent-card.json` | Canonical (0.3.0) | `baselith.core.a2a.router.AGENT_CARD_PATH` |
| `/.well-known/agent.json` | Pre-0.3.0 alias, still served | `LEGACY_AGENT_CARD_PATH` |
| `/a2a/agent-card` | Convenience alias | — |

All three serve an identical body, and all three are mounted by both
`create_wellknown_router` and the `include_wellknown` sub-router of
`create_a2a_router`. Point new peers at the canonical path; keep the alias for
the ones you do not control.

To advertise a custom card from any FastAPI app **without** a full JSON-RPC
backend, use the discovery-only router:

```python
from fastapi import FastAPI
from baselith.core.a2a import AgentCard, AgentCapabilities
from baselith.core.a2a.router import create_wellknown_router

card = AgentCard(
    name="my-agent",
    description="…",
    version="1.0.0",
    agentCapabilities=AgentCapabilities(streaming=True),
)
app = FastAPI()
app.include_router(create_wellknown_router(card))
```

For the full JSON-RPC task backend (`message/send`, `tasks/get`,
`tasks/cancel`), use `create_a2a_router(server)` instead — by default it also
exposes the well-known endpoint.

!!! note "The main app mounts discovery only"
    `baselith.core.api.factory` includes `create_wellknown_router` and nothing else from
    `baselith/core/a2a`: the JSON-RPC endpoint (`POST /a2a`, `message/stream`, the
    guards) is not mounted by the default app, so its card advertises
    `streaming: false`. Include `create_a2a_router(server)` in your own app, or
    run `create_standalone_app`, to serve it.

### Streaming (`message/stream`)

A card built with `streaming=True` is honoured when the JSON-RPC backend is
mounted: `create_a2a_router` serves `message/stream` as **Server-Sent Events**
(`text/event-stream`). Each A2A event is one `data:` frame; the sequence is the
task snapshot followed by a terminal `status-update` event carrying
`final: true`. Conformant peers read until `final: true` — previously this
method returned `UNSUPPORTED_OPERATION`, which broke those peers.

A quiet stream is kept warm: while the agent produces nothing, the framer
(`baselith.core.a2a.router.sse_frames`) emits an SSE comment frame (`:`) every
`SSE_KEEPALIVE_SECONDS` (15s) so intermediaries do not drop the connection, and
the producer runs as its own task behind a bounded 64-event queue — a peer that
reads slower than the agent emits applies backpressure to the agent rather than
to the process's memory. A trailing comment frame after the last `data:` frame
is conformant; clients ignore it. When the consumer goes away the producer task
is cancelled, so no agent turn outlives the peer that asked for it.

`A2AServer.dispatch_stream(request)` is the async-iterator counterpart to
`dispatch(request)`; a sync `dispatch()` of `message/stream` still returns the
final task in one response. The card also carries a `protocolVersion` field
(A2A `0.3.0`, distinct from the agent's own `version`) so peers can negotiate.

### Task re-subscription & push notifications

`tasks/resubscribe` is served (`baselith/core/a2a/task_streams.py`): over the streaming
endpoint it replays the task snapshot followed by the terminal
`status-update` (`final: true`) — the tail a reconnecting client needs; over
sync `dispatch()` it returns the current snapshot. Unknown ids get the spec's
`TaskNotFoundError` (-32001). An orphaned task is failed before it is replayed
(see [Orphaned tasks](#orphaned-tasks)), so the `final: true` event always
carries a terminal state.

Push-notification configuration is answered with the spec's
`PushNotificationNotSupportedError` (-32003) — the conformant reply for an agent
whose card advertises `pushNotifications: false` — rather than a generic
`method_not_found`. Six spellings land there:

| Method | Status |
|---|---|
| `tasks/pushNotificationConfig/set` | 0.3.0 |
| `tasks/pushNotificationConfig/get` | 0.3.0 |
| `tasks/pushNotificationConfig/list` | 0.3.0 |
| `tasks/pushNotificationConfig/delete` | 0.3.0 |
| `tasks/pushNotification/set` | 0.2 alias, **deprecated** |
| `tasks/pushNotification/get` | 0.2 alias, **deprecated** |

The deprecated pair keeps working so peers pinned to the older spelling are not
broken, but each call logs `a2a_deprecated_push_notification_method`. The sets are
exported as `PUSH_NOTIFICATION_METHODS` and
`DEPRECATED_PUSH_NOTIFICATION_METHODS` from `baselith.core.a2a.protocol`, so peer tooling
can agree with the server instead of maintaining its own list.

### Task states

`TaskState` follows A2A 0.3.0. Two members are easy to miss, and both are
**non-terminal**:

| State | Meaning |
|---|---|
| `auth-required` | The client must authenticate (or step up) before the agent can continue — distinct from `input-required`, which asks for task *content*. A peer that cannot tell them apart re-prompts a human for data when it should be refreshing a token. |
| `unknown` | The agent cannot determine the state. Deserializing a peer's task in this state used to raise `ValueError`, so one unrecognisable task poisoned the whole exchange. |

### Messages, timestamps and error codes on the wire

What a conformant 0.3.0 peer reads off every response, and what the server
reads off every request:

* **`Message`** carries `kind: "message"` and the optional `taskId`,
  `contextId`, `referenceTaskIds` and `extensions` members. A follow-up (for
  instance the reply to an `input-required` task) names the task and context it
  belongs to *on the message*, which is where the specification puts them —
  `message/send` params have no `contextId`. The server resolves the context
  with `A2AServer.resolve_context(message, params)`: the message's `contextId`,
  else the context of the task its `taskId` names, else the pre-0.3.0
  `params.contextId` (still honoured, so older callers keep working), else a
  new context. A `taskId` the store does not hold is answered with
  `TaskNotFoundError`. `handle_message` receives the whole `Message`, so a
  subclass reads `message.taskId` to resume its own work; the base class does
  not resume a task for you. A message arriving without `kind` or ids (an older
  peer) still loads. `JSONRPCRequest.message_send(..., context_id=...)` puts the
  context on the message and leaves the caller's dict untouched.
* **`status.timestamp`** is serialised as ISO 8601 UTC with milliseconds
  (`2026-01-01T00:00:00.000Z`). `TaskStatus.timestamp` stays epoch seconds in
  Python (orphan detection does arithmetic on it). Reading accepts the ISO form,
  a timestamp with an offset (a missing offset means UTC), and epoch seconds as
  a number or numeric string — the form older peers sent and rows already in a
  Postgres task store hold. Anything else raises `ValueError`.
* **Error codes** follow the specification's table; the code and message are in
  `ErrorCode`.

| Code | `ErrorCode` member | Raised when |
|---|---|---|
| `-32001` | `TASK_NOT_FOUND` | `tasks/get`, `tasks/cancel`, `tasks/resubscribe` or a `message.taskId` names an unknown task |
| `-32002` | `TASK_NOT_CANCELABLE` | `tasks/cancel` of a task already in a terminal state |
| `-32003` | `PUSH_NOTIFICATION_NOT_SUPPORTED` | any push-notification method |
| `-32004` | `UNSUPPORTED_OPERATION` | reserved by the specification, not produced by the base server |
| `-32005` | `CONTENT_TYPE_NOT_SUPPORTED` | reserved, not produced by the base server |
| `-32006` | `INVALID_AGENT_RESPONSE` | reserved, not produced by the base server |
| `-32007` | `AUTHENTICATED_EXTENDED_CARD_NOT_CONFIGURED` | reserved, not produced by the base server |
| `-32008` / `-32009` | guards | rate limited / body too large (see [Endpoint guards](#endpoint-guards-rate-limit-and-body-cap)) |
| `-32010` | guards | `401`, request signing required or invalid |

`ErrorCode.TIMEOUT` and `ErrorCode.CAPABILITY_NOT_FOUND` are BaselithCore's own
(`-32050`, `-32051`, used by the in-process legacy wrapper) and sit outside the
specification's range. They used to be `-32001` / `-32002`.

!!! warning "Older BaselithCore servers numbered the errors differently"
    Before this table matched the specification, a BaselithCore server sent
    task-not-found as `-32003`, task-not-cancelable as `-32004` and
    push-notification-unsupported as `-32007`, and its `401` body used `-32001`.
    `A2AClient` reads both generations: `A2AResponse.error_code` is always the
    specification's code, and `A2AResponse.raw_error_code` is the number the peer
    sent. The numbers overlap, so a legacy code is reinterpreted only when the
    message is the one the older server sent with it
    (`baselith.core.a2a.protocol.canonical_error_code`); a conformant peer's
    `-32003` stays "push notifications unsupported". For a peer that parses our
    responses itself: the codes above changed, the timestamps are now strings, and
    messages carry `kind`.

---

## A2A Client

`A2AClient` is an async HTTP client (uses `httpx`) bound to a single target
agent card. It manages connect/close lifecycle, retries, and a built-in
circuit breaker.

!!! note "Endpoint scheme validation & SSRF guard"
    The client enforces an `http(s)` scheme on the agent card's endpoint, so a
    malicious or misconfigured card cannot coerce the client into `file://` /
    `gopher://` style requests — a `ValueError` is raised on first use.
    Requests go through `baselith.core.security.http.create_hardened_async_client`,
    which re-validates and IP-pins every request/redirect (DNS-rebinding
    defense). The `allow_internal_endpoints` default is **environment-aware**
    when `A2A_ALLOW_INTERNAL_ENDPOINTS` is unset: private/internal hosts are
    **allowed in development** (A2A meshes commonly run peer agents on internal
    networks) but **denied in production**, so a malicious card cannot steer a
    peer request at cloud metadata (`169.254.169.254`), Redis, or Postgres —
    the same deny-by-default posture as the MCP and webhook SSRF guards. An
    explicit `A2A_ALLOW_INTERNAL_ENDPOINTS` (or the `allow_internal_endpoints`
    kwarg) overrides in **both** directions: set `true` to opt a private-mesh
    production deployment back in, `false` to lock down a dev box.

```python
from baselith.core.a2a import A2AClient, A2AClientConfig

config = A2AClientConfig(
    timeout=30.0,
    max_retries=3,
    retry_delay=1.0,
    retry_backoff=2.0,
    circuit_breaker_threshold=5,
    circuit_breaker_timeout=60.0,
)

client = A2AClient(analyst_card, config=config)
await client.connect()

response = await client.invoke(
    "analyze",
    params={"data": data, "metrics": ["mean", "std", "correlation"]},
    timeout=60,  # optional per-call override
)

if response.success:
    print(response.result)
else:
    print(response.error_code, response.error_message)

print(f"{response.latency_ms:.1f} ms")

# Health and cleanup
healthy = await client.health_check()    # bool
await client.close()
```

!!! warning "Client API surface"
    The constructor is `A2AClient(agent_card, config=None)` — retry/backoff
    settings live on `A2AClientConfig`, not as constructor kwargs. The only
    request method is `invoke(method, params=None, timeout=None)`; there is
    no `request()` or `stream_request()`. The **server** does serve
    `message/stream` as SSE (see [Streaming](#streaming-messagestream)), but
    `A2AClient` has no SSE consumer — read the `text/event-stream` response
    with your own HTTP client, or call `A2AServer.dispatch_stream()` directly
    when the peer is in-process.

!!! note "Wire format"
    `invoke(method, params)` sends a JSON-RPC 2.0 request to
    `POST {endpoint}/a2a`, the route `create_a2a_router` serves, signed as
    described below. `method` is the JSON-RPC method name, so against an
    `A2AServer` use the A2A methods (`message/send`, `tasks/get`,
    `tasks/cancel`) with the params that method expects, as in the example
    below. A JSON-RPC `error` object comes back as a failed `A2AResponse`
    carrying the peer's `error_message`, the specification's code as
    `error_code` (a code an older BaselithCore peer sent is translated, see
    [Messages, timestamps and error codes](#messages-timestamps-and-error-codes-on-the-wire))
    and the number it actually sent as `raw_error_code`; a deliberate
    application error is not retried. Transport errors, timeouts and `5xx` are.

```python
from baselith.core.a2a.types import Message

response = await client.invoke(
    "message/send", {"message": Message.user_message("hi").to_dict()}
)
# response.result is the Task object as a dict
```

### Request signing (HMAC)

When `BASELITH_A2A_SHARED_SECRET` is set, every outgoing request is signed
with HMAC-SHA256 over the exact wire bytes (`X-A2A-Timestamp` /
`X-A2A-Nonce` / `X-A2A-Signature` headers), and the A2A router rejects
requests with a missing, stale (±300 s skew window), or invalid signature
with **401** (JSON-RPC `error.code = -32010`) before any processing. The comparison is constant-time over
UTF-8 bytes, so a peer-supplied `X-A2A-Signature` with non-ASCII characters is
a clean rejection rather than a `TypeError` (and a `500`). The same holds for
every value the peer supplies: a non-ASCII `X-A2A-Timestamp`, `X-A2A-Nonce` or
`X-A2A-Peer`, a timestamp that is not a number or is too long to set against
the clock, and a peer id followed by a newline all get the ordinary `401`. Set
the same secret on all peers of the mesh.

The nonce is bound into the MAC and is **single-use** within the skew window,
so a captured request cannot be replayed. A nonce-less request — even with a
valid legacy MAC — is refused unless the operator opts into the deprecated
compatibility window with `BASELITH_A2A_ALLOW_LEGACY_NONCELESS=true` while
older peers are upgraded. (This flag and `BASELITH_A2A_ALLOW_UNAUTHENTICATED`
are read by the shared boolean parser, see [Configuration › Boolean environment flags](config.md#boolean-environment-flags).) The single-use ledger is **Redis-backed** (one
atomic `SET NX EX` per nonce, key prefix `baselith:a2a:nonce:`) when the
deployment's cache backend is genuinely Redis (`CACHE_BACKEND=redis` with a
`CACHE_REDIS_URL` set), which makes single-use hold **across replicas**.
Otherwise the ledger is per-process, where the residual exposure is one skew
window per replica. A Redis outage degrades per-call to the process-local
ledger with a warning — towards the documented per-replica posture, never
towards accepting replays outright.

The claim goes to a *synchronous* Redis client, so an async caller should use
`await averify_signature(...)` (same arguments, same decisions): it runs the
claim in a worker thread instead of freezing the event loop for the round trip.
The same pattern covers the other single-use guards: `RedisClaimLedger.aclaim`
(workflow triggers) and the AP2 `RedisReplayGuard.aregister_once` (still
fail-closed).

#### Per-peer identity (`X-A2A-Peer`)

With ONE mesh-wide secret every peer can both mint and verify, so any
compromised peer can impersonate all others. Setting `BASELITH_A2A_PEER_ID`
on a sender makes it declare — and MAC-bind — its identity in the
`X-A2A-Peer` header, signing with **its own** secret; the verifier resolves
that peer's secret from `BASELITH_A2A_PEER_SECRETS`
(`peerA=secretA,peerB=secretB`). A request that declares a peer **must**
verify against that peer's entry (unknown peer, or a captured request
relabeled to another id, is rejected — the id is inside the MAC, so the
header cannot be swapped; there is deliberately no fallback to the shared
secret). Peer ids match `[A-Za-z0-9_-]{1,64}`. A leaked secret now exposes
one identity instead of the whole mesh; true non-repudiation would need
asymmetric signatures, out of scope for the HMAC transport. Requests without
the header keep the legacy shared-secret path, so a mesh can migrate peer by
peer.

Once a request is accepted with a declared peer, that peer id is as
authenticated as a token's `client_id`, and the agent turn runs under an
[agent principal](auth.md#the-agent-principal) whose `client_id` is the peer
(for `message/send`, `message/stream` and the other methods alike), so the audit
record, the tool-hook events and an approval request say which peer asked. Only
a *verified* peer is recorded: a request signed with the shared secret, a
deployment that accepts unsigned requests and a forged header all leave the
turn without a principal. A peer is named, not narrowed (it has no `scopes`);
per-peer grants are not part of the transport.

Without the secret the dispatch endpoint **fails closed in production**:
unsigned requests are rejected (`401`) unless the operator explicitly opts in
with `BASELITH_A2A_ALLOW_UNAUTHENTICATED=true`. Outside production the protocol
stays unauthenticated (backward compatible) and a CRITICAL log fires. Helpers
live in `baselith.core.a2a.security` (`build_signature_headers`, `verify_signature`,
`unauthenticated_a2a_allowed`).

!!! warning "`APP_ENV=prod` now counts as production"
    Both this gate and the client's internal-host deny below ask
    `baselith.core.utils.runtime_env.is_production_env()`. `baselith.core.a2a.security` used to
    match the literal string `production` on its own, so a mesh running
    `APP_ENV=prod` accepted unsigned peer requests and allowed internal
    endpoints. `prod`, `prd` and `live` now resolve to `production`, and an
    environment name the framework cannot classify is treated as production
    too — see [Configuration › Runtime
    environment](config.md#runtime-environment). Set
    `BASELITH_A2A_SHARED_SECRET` on every peer before upgrading such a mesh.

### Endpoint guards: rate limit and body cap

Signing is authentication, not admission control — and outside production it is
not even required. `baselith.core.a2a.guards` therefore meters the `POST /a2a` JSON-RPC
endpoint before any dispatch work happens:

| Guard | Default | Environment variable |
|-------|---------|----------------------|
| Per-source-IP rate limit | 120 requests/minute | `BASELITH_A2A_RATE_LIMIT_PER_MINUTE` (`0` disables) |
| Request body cap | 1 MiB | `BASELITH_A2A_MAX_BODY_BYTES` (`0` disables) |

The limiter is the same `baselith.core.middleware.rate_limiter.RateLimiter`
`SecurityManager` uses for the HTTP API (Redis fixed window, in-memory
fallback, `RATE_LIMIT_FAIL_MODE` honoured) and buckets on the same
`<scope>:<ip>` key shape — here `a2a:<source ip>`. One limiter is built lazily
per router; if it cannot be constructed the endpoint keeps serving and logs a
warning.

Both guards run **before** signature verification, so an unauthenticated (or
bogus-but-signed) flood costs no HMAC work. Rejections keep the JSON-RPC
envelope: `429` with `error.code = -32008` (carrying `Retry-After` /
`RateLimit-*` from the limiter), `413` with `-32009` for an oversized body, and
`503` with `-32000` when the limiter backend is down under
`RATE_LIMIT_FAIL_MODE=closed`. The body is streamed and aborted at the cap, so
a chunked payload with no `Content-Length` is never fully buffered.

### Client pool

`A2AClientPool` lazily creates and caches one `A2AClient` per agent name:

```python
from baselith.core.a2a import A2AClientPool

pool = A2AClientPool(config)
client = await pool.get_client(analyst_card)
results = await pool.health_check_all()   # {agent_name: bool}
await pool.close_all()
```

---

## A2A Server

`A2AServer` is an **abstract base class**. Subclass it and implement
`handle_message`; the base provides JSON-RPC dispatch and task lifecycle.

```python
from baselith.core.a2a import A2AServer, AgentCard, InMemoryTaskStore
from baselith.core.a2a import Message, Task, TaskState


class AnalyzerAgent(A2AServer):
    async def handle_message(self, message, context_id, metadata=None) -> Task:
        task = self.create_task(TaskState.WORKING, context_id)

        text = "".join(p.text for p in message.parts if hasattr(p, "text"))
        result = await analyze_data(text)

        task.add_artifact(self.create_text_artifact(result, name="analysis"))
        task.update_state(TaskState.COMPLETED, Message.agent_message(result))
        return task


server = AnalyzerAgent(my_agent_card, task_store=InMemoryTaskStore())

# Dispatch a raw JSON-RPC request dict (method/send, tasks/get, tasks/cancel)
response_dict = await server.dispatch(request_dict)
```

A ready-made `EchoA2AServer` is provided for testing — it echoes the inbound
text back as both a message and an artifact.

!!! warning "Server API surface"
    There is no `@server.handler(...)` decorator and no `server.start(port)`.
    Routing is method-based (`message/send`, `tasks/get`, `tasks/cancel`)
    inside `dispatch`.

To serve over HTTP, mount the router:

```python
from baselith.core.a2a import create_a2a_router, create_standalone_app

# Add to an existing FastAPI app:
app.include_router(create_a2a_router(server))

# Or build a standalone app and run with uvicorn:
standalone = create_standalone_app(server)
```

### Standalone app perimeter

`create_standalone_app(server, title=None, version=None)` is a documented
deployment shape, not a demo: it faces peer agents directly, **without** the
middleware stack `baselith.core.api.factory` assembles. It therefore mounts the two
perimeter guards a bare `FastAPI` has no equivalent for — both pure ASGI, so
they add no per-request task hop:

| Middleware | Why it is not optional here |
|------------|------------------------------|
| `RequestSizeLimitMiddleware` | An unbounded body is a trivial memory-exhaustion vector; oversized requests get `413` (`SecurityConfig.max_request_size_bytes`, default 10 MiB; `0` disables) |
| `SecurityHeadersMiddleware` | A response with no CSP/HSTS/nosniff is one an embedded browser will happily over-trust |

Both are imported lazily from `baselith.core.middleware.security_headers`, and the import
is guarded: if they are unavailable the app still comes up, with a warning
logged rather than a failed bring-up. See
[Middleware](middleware.md#requestsizelimitmiddleware).

!!! warning "What the standalone app does *not* mount"
    No CORS, no CSRF, no authentication, no trusted-host validation. Those stay
    the deployer's responsibility — put the app behind your own gateway, and set
    `BASELITH_A2A_SHARED_SECRET` so the dispatch endpoint actually authenticates
    its peers (see [Request signing](#request-signing-hmac) above). The two
    middlewares listed here are a floor, not a stack. The dispatch endpoint
    itself carries its own per-IP rate limit and body cap in every deployment
    shape (see [Endpoint guards](#endpoint-guards-rate-limit-and-body-cap)), but a
    per-IP budget is not a substitute for an edge WAF.

### Error disclosure

An unhandled exception inside `dispatch`, `dispatch_stream` or the message
handlers becomes a bare JSON-RPC internal error — `-32603`, message
`"Internal error"`, **no `data` member**:

```json
{"jsonrpc": "2.0", "id": "req-1", "error": {"code": -32603, "message": "Internal error"}}
```

The exception itself is recorded with `logger.exception` and never crosses the
wire. `JSONRPCError.internal_error()` still accepts a `data` argument for
local/diagnostic use, but nothing on a peer-reachable path passes one: an
exception's text names psycopg/redis internals, driver versions and filesystem
paths, and `to_dict` serializes `data` verbatim. This mirrors what
`baselith.core.api.errors.unhandled_exception_handler` does on the HTTP surface and what
[Auth](auth.md#error-disclosure-the-401-body-says-nothing) does for `401`
bodies. Protocol-level errors that are *not* exception text — task not found,
push-notification unsupported, rate limited — keep their specific codes and
payloads.

### Task storage

`TaskStore` is an abstract async interface (`get`, `save`, `delete`).
`InMemoryTaskStore` is the default development/testing implementation.

For production, `PostgresTaskStore` (`baselith/core/a2a/task_store_postgres.py`)
persists tasks as tenant-scoped JSONB rows on the shared async pool — a peer
polling `tasks/get` across a restart or redeploy still finds its task. Same
conventions as the durable checkpoint store: idempotent self-initializing DDL
(`await store.initialize()`), ambient-tenant row scoping.

```python
from baselith.core.a2a import PostgresTaskStore

store = PostgresTaskStore()
await store.initialize()                       # idempotent DDL
server = AnalyzerAgent(my_agent_card, task_store=store)
```

!!! info "Who creates the table"
    `initialize()` skips its DDL when `DB_RUNTIME_DDL` is off — the
    production default, where
    [migration 007](db.md#who-creates-the-schema) owns the
    schema and the runtime role holds no DDL rights. The call stays safe
    either way: with the gate off the table is expected to exist already.

### Orphaned tasks

A server that returns a `working` task and finishes it in the background
updates the task later — unless the process dies first. Without a cleanup the
row stayed `working` forever (in Postgres, across every restart) and a peer
polling `tasks/get` polled forever. `baselith/core/a2a/task_orphans.py` closes
that in two ways:

* **On poll (always on).** `tasks/get` and `tasks/resubscribe` fail a
  `submitted`/`working` task whose last status change (`status.timestamp`) is
  older than the server's `orphan_timeout_seconds`, save it, and return it.
  The task moves to `failed` with an agent status message
  (`Task orphaned: no progress for …s (timeout …s); presumed lost to a crash or
  restart.`) and `metadata.orphaned = {silence_seconds, timeout_seconds}`.
* **Sweep (opt-in).** `sweep_orphaned_tasks(store, max_age_seconds=3600.0,
  limit=100)` fails every such task in the store whether or not anyone polls —
  call it from your scheduler. It needs the store's optional `fail_orphaned`
  method, which `InMemoryTaskStore` and `PostgresTaskStore` implement; a
  store without it is skipped with a warning. The Postgres sweep reads across
  tenants under `system_tenant_scope()`, measures silence from the row's
  `updated_at` (its last save), keeps each row's own `tenant_id`, and writes
  with a conditional `UPDATE` that leaves a row alone if it moved since it was
  read (a live worker saved progress, or another replica's sweep won). All the
  tasks of one sweep are failed in **one** `UPDATE` (`unnest` arrays carry each
  row's `(status, updated_at)` as read, and the update matches a row only while it
  still equals them), so a sweep is one statement, not one per task. Migration
  `018_live_run_partial_indexes` adds `ix_a2a_tasks_live ON a2a_tasks (tenant_id)
  WHERE status IN ('submitted', 'working')`, so finding the candidates reads the
  few live rows instead of the table (9.1 ms to 0.04 ms on 300,000 finished tasks).
  `PostgresTaskStore.purge_terminal(older_than_seconds)` deletes `completed`,
  `canceled`, `failed` and `rejected` tasks in bounded batches (opt-in:
  `RETENTION_A2A_TASK_DAYS`, default `0` keeps them). Tasks of a tenant
  under a [destruction hold](privacy.md#destruction-holds) are kept: a task does not
  say whom it is about.

```python
from baselith.core.a2a import PostgresTaskStore
from baselith.core.a2a.task_orphans import sweep_orphaned_tasks

server = AnalyzerAgent(card, task_store=store, orphan_timeout_seconds=1800.0)
failed_ids = await sweep_orphaned_tasks(store, max_age_seconds=1800.0)
```

| Setting | Default | Meaning |
|---|---|---|
| `A2AServer(orphan_timeout_seconds=...)` | `3600.0` | Silence before a polled task is failed; `None` disables the check. |
| `sweep_orphaned_tasks(max_age_seconds=...)` | `3600.0` | Silence before the sweep fails a task. |
| `sweep_orphaned_tasks(limit=...)` | `100` | Tasks failed per call; a backlog drains across calls. |

`input-required` and `auth-required` tasks are never touched — they wait on the
client or a human, not on a worker that might have died. Pick a timeout well
above your longest legitimate background job: a worker that is merely slow and
saves its result after the timeout overwrites the `failed` state, but a client
that already stopped polling will not see it.

---

## Complete Flow

```mermaid
sequenceDiagram
    participant A as Agent A
    participant D as Discovery (in-process)
    participant B as Agent B (A2AServer)

    A->>D: find_by_capability("summarization")
    D-->>A: [AgentCard B]

    A->>B: client.invoke("summarize", params)
    B->>B: handle_message -> Task
    B-->>A: A2AResponse(success, result)
```

---

## A2UI — Agent-to-UI blueprint schema

`baselith/core/a2a/a2ui.py` defines a closed-whitelist JSON schema for any UI an
agent emits. The agent never returns raw HTML or JavaScript; it emits a
JSON tree of pre-approved components and the client renders the tree
natively (web, mobile, desktop). The schema rejects unknown component
types at the boundary, eliminating an entire class of code-injection
risk.

### Whitelisted components

| Component | Purpose |
|-----------|---------|
| `Container` | Layout group, holds `children` |
| `Text` | Plain text block |
| `Heading` | Heading level 1-6 |
| `Button` | Action trigger (`action`, `payload`) |
| `Link` | URL link |
| `Image` | `src` + `alt` |
| `Input` | Form field (text/number/email/password/textarea) |
| `Form` | Holds inputs and a submit `action` |
| `List` + `ListItem` | Ordered/unordered list |
| `Divider` | Visual separator |
| `Badge` | Tagged label with semantic tone (neutral/success/warning/danger/info) |

The schema enforces two structural caps to prevent denial-of-service via
runaway nesting: `MAX_TREE_DEPTH` (default 16) and `MAX_TREE_NODES`
(default 256).

Those caps count components. The fields of one component are bounded too:

| Field | Bound | Why |
| ----- | ----- | --- |
| `action` (`Button`, `Form`) | An event name: 1 to 128 characters of `A-Z a-z 0-9 _ . : - /`, with no URL scheme and no leading `//` | The host application dispatches the event; the same blueprint is rendered on surfaces that have no URL to post to. A client that put a URL into `<form action>` or a click handler would run `javascript:` or send what the user typed to another origin |
| `id` (every component) | At most 128 characters (`MAX_ID_LENGTH`) | |
| `metadata` (every component), `payload` (`Button`) | JSON values only, at most 16 KiB as compact UTF-8 JSON (`MAX_FREEFORM_BYTES`) and 8 levels deep, the mapping itself being level 1 (`MAX_FREEFORM_DEPTH`) | Without it one node could carry megabytes to every client that renders it |

`submit_feedback`, `orders.refund`, `orders/refund` and `orders/v2:refund` are
valid actions; `https://example.com/submit`, `javascript:alert(1)`, `mailto:a`
and `//example.com/x` are refused. So is `orders:refund`: a word followed by `:`
is what a browser reads as a scheme, so namespace an event with `.` or `/`. A
client maps the event name to what it does; it never follows it.

### Validation entry point

```python
from baselith.core.a2a.a2ui import A2UIBlueprint, validate_blueprint

payload = {
    "schema_version": "a2ui/v1",
    "root": {
        "type": "container",
        "children": [
            {"type": "heading", "content": "Order #42", "level": 2},
            {"type": "text", "content": "Estimated delivery: tomorrow"},
            {
                "type": "form",
                "action": "submit_feedback",
                "children": [
                    {"type": "input", "name": "rating", "input_type": "number"},
                    {"type": "button", "label": "Send", "action": "submit"},
                ],
            },
        ],
    },
}

blueprint: A2UIBlueprint = validate_blueprint(payload)
```

`validate_blueprint` raises `A2UIValidationError` on bounds violation,
and Pydantic raises a `ValidationError` on unknown component types,
forbidden extra fields, a wrong schema version, or a field outside the
bounds above. Reject the agent's
output at the controller layer; never relay an unvalidated payload.
