---
title: Webhooks
description: Outbound event delivery with HMAC signing, retries, and dead-lettering
---

The `baselith/core/webhooks` subsystem delivers framework events to external consumers
over HTTP. It signs every payload (HMAC-SHA256), enforces an SSRF guard on
target URLs, retries with backoff, and dead-letters deliveries that exhaust
their attempts so they can be inspected and replayed.

The feature is **opt-in** (`WEBHOOKS_ENABLED`) and additive: emission is a no-op
until enabled, so call sites can fire events unconditionally.

## Architecture

```mermaid
graph LR
    App[emit event] --> Service[WebhookService]
    Service --> Store[(WebhookStore)]
    Service --> Dispatcher[WebhookDispatcher]
    Dispatcher -->|SSRF check + HMAC sign + retry| Endpoint[(Subscriber URL)]
    Dispatcher -->|on exhaustion| DLQ[failed delivery records]
```

- **`WebhookService`** — public facade: register endpoints, `emit()` events
  (fans out concurrently to subscribers), and `replay_delivery()`.
- **`WebhookDispatcher`** — signs, SSRF-checks, POSTs with bounded retries, and
  records the outcome.
- **`WebhookStore`** — pluggable persistence behind one Protocol:
  `InMemoryWebhookStore` by default, `PostgresWebhookStore` with
  `WEBHOOK_STORE=postgres` (see [Durable store](#durable-store-webhook_storepostgres)).

### Durable store (`WEBHOOK_STORE=postgres`)

The in-memory store is process-local: endpoints and delivery records vanish on
restart and are invisible to a second replica — and to the RQ worker, which is
where the `agent.*` events are emitted — so an endpoint registered through the
API can silently never fire in a multi-process deployment.
`get_webhook_service()` reads `WEBHOOK_STORE` once, when it builds the global
service: `memory` (the default) keeps the in-memory store, `postgres` selects
`PostgresWebhookStore` (`baselith/core/webhooks/store_postgres.py`).

- **Schema.** The `webhook_endpoints` and `webhook_deliveries` tables are
  created only by `baselith/core/db/migrations/versions/011_webhooks.py` — the store runs no DDL,
  so apply the migration first. Both tables carry the `tenant_isolation`
  row-level-security policy, including the system-tenant escape, and are listed
  in `baselith.core.db.ddl.RLS_PROTECTED_TABLES` (see
  [Multi-Tenancy › Row-Level Security](../advanced/multi-tenancy.md#defense-in-depth-row-level-security)).
- **Secrets at rest.** An endpoint's signing `secret` and its `headers` (which
  routinely carry an `Authorization` value) are encrypted with the process field
  encryptor (AES-256-GCM, keys from `DATA_ENCRYPTION_KEYS`), bound to the
  endpoint id as associated data so a ciphertext cannot be moved to another
  row. Without keys they are stored as written and the store logs
  `webhook_secrets_stored_unencrypted` once. Reading an **encrypted** row
  without keys raises `RuntimeError` rather than sign deliveries with the wrong
  secret; plaintext rows written before the keys were configured keep reading
  after they are.
- **Retention.** `PostgresWebhookStore.purge_deliveries_before(cutoff)` deletes
  delivery records created before `cutoff` (unix seconds) and returns the count,
  in bounded batches (`RETENTION_DELETE_BATCH_ROWS`, one commit each; with
  `finished_only=True` it keeps deliveries still `pending`). Set
  `RETENTION_WEBHOOK_DELIVERY_DAYS` to have the retention scheduler call it daily
  with `finished_only=True`, and `RETENTION_WEBHOOK_OUTBOX_DAYS` to have it drop
  `dead`-lettered outbox entries (`PostgresOutbox.purge_dead`); both default to `0`
  (keep forever), see [Runtime-state retention](privacy.md#runtime-state-retention-retention_days).
  Deliveries and outbox entries of a tenant under a
  [destruction hold](privacy.md#destruction-holds) are kept.
  Without them, call it from your own job. The delivery listing
  (`list_deliveries`) is served by the read replica when `DB_REPLICA_URL` is set.
  Migration
  `012_webhook_retention_idx` adds `ix_webhook_deliveries_created_at`, so the
  sweep is an index range scan over the expired rows instead of a read of the
  whole `(tenant_id, created_at)` index.

```python
import time

from baselith.core.webhooks.store_postgres import PostgresWebhookStore

store = PostgresWebhookStore()
removed = await store.purge_deliveries_before(time.time() - 30 * 86400)
```

### Transactional outbox (`WEBHOOK_OUTBOX_ENABLED`)

`emit` delivers inside the calling process. If that process dies between the
business commit and the delivery, the event is lost: the data changed and no
subscriber heard of it. `WebhookService.publish` closes that gap. With
`WEBHOOK_OUTBOX_ENABLED=true` it writes the event to the `webhook_outbox` table
and returns; a relay running in every API process then delivers it, so any
replica can finish what a dead one started. With the outbox off, `publish` is a
plain `emit`. The terminal `agent.completed` / `agent.failed` events of the RQ
worker go through `publish`.

```python
async with get_async_cursor() as cur:
    await cur.execute("UPDATE orders SET status = 'paid' WHERE id = %s", (order_id,))
    # Same transaction: the change and its event commit together or not at all.
    await get_webhook_service().publish(
        "order.paid", {"order_id": order_id}, tenant_id=tenant, cur=cur
    )
```

- **At least once.** A relay that dies after delivering and before deleting the
  row delivers the event again. The event `id` is stable, so a receiver
  deduplicates on the `id` in the envelope.
- **Per-endpoint retries stay with the dispatcher.** The outbox guarantees the
  event was *dispatched*: a row is deleted once every subscribed endpoint was
  attempted. A failing endpoint is retried, dead-lettered and replayed through
  the delivery records, as before.
- **Failures of the pipeline itself** (database unreachable, a crash) reschedule
  the row with exponential backoff, capped at 300 s. After
  `WEBHOOK_OUTBOX_MAX_ATTEMPTS` it is parked with `status = 'dead'` and its
  `last_error`, for an operator to inspect.
- **No ordering** across events.
- **Several relays are safe.** A claim takes a lease (`FOR UPDATE SKIP LOCKED`)
  measured on the database clock, so two replicas never deliver the same row at
  once and clock skew cannot hand over a live lease. Keep
  `WEBHOOK_OUTBOX_LEASE_SECONDS` above one event's worst-case delivery time.
- **A poll that finds nothing due reads the index, not the queue.** The time
  tests in the `WHERE` clauses of the claim and of the dead-entry purge compare
  against `now()`; the values that are written (`locked_until`,
  `next_attempt_at`) still read `clock_timestamp()`. Both are the database
  clock, a statement apart at most, but `clock_timestamp()` is volatile: Postgres
  must call it again for every row, so a comparison against it cannot use an
  index. Measured on Postgres 16 with 300,000 pending rows, none of them due,
  the claim went from 23,899 buffers and 89.7 ms to 3 buffers and 0.02 ms, per
  poll and per replica.
- **One subscriber lookup per `(tenant, event type)` in a batch.** The relay asks
  `WebhookService.subscribers` once for each pair a claimed batch holds and
  hands the answer to every row of that pair, instead of asking once per row.
- **At most 4 rows are settled at a time.** Deleting a delivered row,
  rescheduling a failed one and burying an exhausted one each take a pooled
  database connection, and a relay runs no more than 4 of them at once
  (`_SETTLE_SLOTS` in `baselith/core/webhooks/relay.py`). The reason is the one
  given for delivery records under
  [Delivery, retries & dead-lettering](#delivery-retries--dead-lettering); the
  guarantee is still at least once.
- **Durable only with `WEBHOOK_STORE=postgres`.** The table comes from migration
  `016_webhook_outbox`. With the `memory` store the outbox queues in-process and
  survives nothing; `cur` is ignored.
- **The backlog is a metric.** Each relay publishes
  `baselith_webhook_outbox_rows{state="pending"|"dead"}`, counted at most every
  30 s. Alert on a `pending` value that keeps growing and on any `dead` row.
  With the `memory` store each process counts only its own queue. Counting the
  `dead` rows and purging them use a partial index (migration
  `022_outbox_dead_index`), so a long list of them does not slow the relay down.

## Enabling & registering

Set `WEBHOOKS_ENABLED=true`. Register endpoints over the API or in code.

### Programmatic

```python
from baselith.core.webhooks import get_webhook_service

service = get_webhook_service()
endpoint = await service.register_endpoint(
    url="https://example.com/hooks/baselith",
    secret="whsec_...",
    event_types={"chat.completed"},   # or {"*"} for all
    tenant_id="acme",
)

# Fire an event — delivered to every matching subscriber.
await service.emit("chat.completed", {"conversation_id": "c1"}, tenant_id="acme")
```

`tenant_id` selects whose endpoints receive the event and defaults to
`"default"`. A caller running on behalf of a tenant must pass it
(`get_current_tenant_id()` inside a request or a job): omitting it delivers
that tenant's payload to the default tenant's subscribers instead.
`parse_signature_header` (`baselith/core/webhooks/signing.py`) returns the
parsed `(timestamp, v1)` pair for callers that remember used signatures — the
header grammar is lenient, so the raw string is not an identity.

`emit` builds the event and hands it to `deliver_event`, which a caller holding
a `WebhookEvent` can use directly. `service.subscribers(tenant_id, event_type)`
returns the tenant's endpoints subscribed to an event type, and
`deliver_event(event, *, endpoints=None)` accepts that list when the caller
already has it (the outbox relay asks once for a whole batch); left out, the
subscribers are looked up as before:

```python
from baselith.core.webhooks import WebhookEvent

event = WebhookEvent(
    type="chat.completed", tenant_id="acme", data={"conversation_id": "c1"}
)
endpoints = await service.subscribers("acme", "chat.completed")
deliveries = await service.deliver_event(event, endpoints=endpoints)
```

Framework components emit through the same seam:

| Event | Emitted by | Payload highlights |
| ----- | ---------- | ------------------ |
| `loop.escalated` | An engineered loop that loses its campaign (see [Loop Engineering › Default escalation](loops.md#default-escalation-escalationpy)) | The resumable outcome payload |
| `agent.completed` | The async agent-run job when a queued run finishes (see [Task Queue › Async agent runs](task-queue.md#async-agent-runs-agentasync)) | `task_id`, `answer`, `metadata` |
| `agent.failed` | The async agent-run job when a queued run raises | `task_id`, `error` |
| `agent.awaiting_approval` | The async agent-run job when a queued run pauses at an approval gate (not terminal for the run; see [Task Queue › Async agent runs](task-queue.md#async-agent-runs-agentasync)) | `task_id`, `run_id`, `pending_approval`, `answer` (the pause notice), `metadata` |
| `workflow.failed` (conventional — the name is the workflow's `on_failure` field) | `WorkflowScheduler` when a scheduled run fails — the scheduler is not started by the default app (see [Workflows › Scheduled workflows](workflows.md#scheduled-workflows-workflowscheduler)) | `workflow_id`, `workflow_name`, `schedule`, `status`, `error` |
| `evaluation.degraded` | The online-evaluation quality monitor when an intent's answer quality degrades — once per fleet with `CACHE_BACKEND=redis`, once per worker otherwise (see [Evaluation › Routing degradations to operators](evaluation.md#routing-degradations)) | `intent`, `source`, `state`, `window_mean`, `reference_mean`, `floor`, `samples`, `reason`, `scope` |
| `evaluation.recovered` | The same monitor when the intent recovers past the hysteresis margin | same as `evaluation.degraded`, `reason: "recovered"` |

All framework emissions are best-effort: a webhook outage never fails the run
that triggered it.

The `evaluation.*` events describe the deployment, not one tenant's request,
so they go to the endpoints of a single operator tenant,
`EVAL_ONLINE_WEBHOOK_TENANT` (default `default`): register the on-call
endpoint from that tenant with `event_types` `["evaluation.degraded",
"evaluation.recovered"]` (or `*`).

### Management API

When enabled, the `api-routers` plugin mounts a scoped management API at
`/webhooks` (gated by [capability scopes](auth.md#capability-scopes-fine-grained-authorization)):

| Method & path                              | Scope            |
| ------------------------------------------ | ---------------- |
| `POST /webhooks`                           | `webhooks:write` |
| `GET /webhooks`                            | `webhooks:read`  |
| `DELETE /webhooks/{id}`                    | `webhooks:write` |
| `GET /webhooks/deliveries`                 | `webhooks:read`  |
| `POST /webhooks/deliveries/{id}/replay`    | `webhooks:write` |

`POST /webhooks` returns the signing `secret` **once** at creation — store it;
it is never returned again (endpoint reads are redacted). The secret is
`whsec_` followed by the standard base64 of 32 random bytes
(`generate_signing_secret()`), the form every Standard Webhooks library accepts
as is (see [Standard Webhooks headers](#standard-webhooks-headers)). Custom `headers` are
redacted the same way in every response (`POST /webhooks` and `GET /webhooks`):
the names are shown, each value is `***`. A header is how an endpoint carries
the receiver's own bearer token, and a `webhooks:read` holder is not the
receiver; the stored endpoint keeps the real values for delivery.

Both list routes are [cursor-paginated](../api/rest.md#pagination) (`limit`
1–200, `cursor`, answered with `next_cursor` / `has_more`). The registration
payload is bounded: `url` ≤ 2048 characters, `description` ≤ 2000, at most 100
`event_types` (each ≤ 128) and 20 custom `headers` (name ≤ 256, value ≤ 4096).
Every route is also served under `/v1` (the unprefixed paths are
[deprecated](../api/rest.md#api-versioning)).

### Tenant isolation

Every endpoint and delivery is scoped to the caller's tenant. List operations
return only the current tenant's resources, and operations that target a
specific id — `DELETE /webhooks/{id}` and `POST /webhooks/deliveries/{id}/replay`
— verify ownership before acting: a resource belonging to another tenant is
treated as **not found** (`404`), so a tenant cannot enumerate, delete, or replay
another tenant's webhooks even with a valid id. Ownership is enforced in
`WebhookService` (not just the router), so every caller is protected.

## Signed payloads

Every delivery carries an `X-Baselith-Signature` header binding a timestamp to
the exact body:

```text
X-Baselith-Signature: t=1718000000,v1=<hex_hmac_sha256>
```

The signed message is `"{t}.{body}"`. Receivers recompute the HMAC with the
shared secret and compare in constant time, rejecting stale timestamps to defeat
replays. The verification helper is part of the server package
(`baselith.core.webhooks.verify_signature`; the hand-written SDKs carry no
signature code):

```python
from baselith.core.webhooks import verify_signature

ok = verify_signature(
    secret="whsec_...",
    body=raw_request_body,           # bytes, exactly as received
    header=request.headers["X-Baselith-Signature"],
)
```

`verify_signature` compares the digests as UTF-8 bytes in constant time, so a
crafted header with non-ASCII characters returns `False` instead of raising
(`hmac.compare_digest` refuses a non-ASCII `str`) — a receiver built on it
answers a clean rejection, not a `500`.

`tolerance_seconds` bounds the timestamp age. Left at `None` (the default) it
reads `WEBHOOK_SIGNATURE_TOLERANCE_SECONDS` (default `300`), so the setting
governs every caller that does not pass an explicit value; pass an integer to
override it per call, or `0` to disable the freshness check.

### Standard Webhooks headers {#standard-webhooks-headers}

Set `WEBHOOK_STANDARD_HEADERS=true` and every delivery also carries the three
headers of the [Standard Webhooks](https://www.standardwebhooks.com/)
specification (v1.0.0), so a receiver can use an off-the-shelf library instead
of hand-written verification. It is additive and off by default:
`X-Baselith-Signature` is sent either way and does not change.

```text
webhook-id: evt_9f2c1a...
webhook-timestamp: 1718000000
webhook-signature: v1,K5oZfzN95Z9UVu1EsfQmfVNQhnkZ2pj9o9NDN/H/pI4=
```

| Header | Value |
| ------ | ----- |
| `webhook-id` | The event `id` (the envelope's `id`). The same on every retry, on an outbox redelivery and on a manual replay. |
| `webhook-timestamp` | Integer unix seconds of **this attempt**. It is the same number as the `t=` of `X-Baselith-Signature` on that attempt and is refreshed on every retry. |
| `webhook-signature` | `v1,` + base64 of `HMAC-SHA256(key, "{webhook-id}.{webhook-timestamp}.{body}")`, where `body` is the exact request body. The header is a space-delimited list; today it holds one entry. |

Only the symmetric `v1` scheme is implemented (no asymmetric `v2a`), and there
is no dual-key rotation yet: to rotate a secret, create a new endpoint and
delete the old one.

**Which key signs.** The key is derived from the stored secret by its shape, so
no endpoint needs migrating:

- A secret that is `whsec_` plus standard, padded base64 of 24 to 64 bytes is
  *native*: the key is the decoded bytes, which is what every Standard
  Webhooks library derives from that same string. This is the form the
  management API issues.
- Any other stored string keys with its UTF-8 bytes, the same key as
  `X-Baselith-Signature`. That covers every secret issued before native
  secrets (`whsec_` followed by a URL-safe token, which no library can decode)
  and any free-form secret registered from code.

An existing endpoint adopts the standard headers without rotating by giving its
receiver `standard_webhooks_secret(secret)`: the secret itself when native,
otherwise `whsec_` plus the base64 of its UTF-8 bytes. In a shell:
`printf 'whsec_%s' "$(printf '%s' "$SECRET" | base64 | tr -d '\n')"`.

**Receiver duties.** The signature proves origin and integrity; the receiver
still has to (1) reject a `webhook-timestamp` outside a tolerance window
(300 seconds is customary), and (2) treat `webhook-id` as an idempotency key:
delivery is at least once, so keep the ids you have processed for at least the
tolerance window and skip a repeat.

```python
from standardwebhooks import Webhook  # the official library

wh = Webhook("whsec_...")  # the secret from POST /webhooks
payload = wh.verify(raw_request_body, dict(request.headers))  # raises on failure
```

Without a third-party library, the same check is
`verify_standard_webhook(secret, headers, body)` in
`baselith.core.webhooks` (header names are matched case-insensitively; a
missing, malformed or stale header, or a bad signature, returns `False`).
`tolerance_seconds` behaves as in `verify_signature` and defaults to
`WEBHOOK_SIGNATURE_TOLERANCE_SECONDS`. `build_standard_headers(secret, msg_id,
body)` builds the three headers for a sender of your own.

The three header names are reserved (see below), so a subscriber's static
headers can neither forge nor shadow them, with or without the setting.

## Delivery, retries & dead-lettering

- Each delivery is attempted up to `WEBHOOK_MAX_ATTEMPTS` times with exponential
  backoff + jitter. Non-2xx responses and network errors are retried. The jitter is drawn
  from `random.SystemRandom`, so no scanner exemption is needed.
- One attempt has one deadline, `WEBHOOK_TIMEOUT_SECONDS`, that covers connect,
  TLS, the request and the response headers together; an endpoint that holds the
  connection open or drips bytes is cut when it runs out and the attempt is
  recorded as `timeout`. Only the status line is used: the response body is
  never read, so an endpoint cannot make the relay buffer what it sends, and
  leaving the request closes the connection. The relay's HTTP client keeps no
  cookies either: one client serves every tenant, so a receiver's `Set-Cookie`
  would be stored for good and sent to the next receiver at the same address.
- A delivery that exhausts its attempts is stored in the `FAILED` state — the
  dead-letter equivalent — and can be replayed via the API or
  `service.replay_delivery(delivery_id)`. A replay re-sends the original
  envelope: same `id` and the same `created_at`, so a receiver sees one event
  delivered again rather than a new one (the signature timestamp is, as on any
  attempt, the time of the send).
- Deliveries run concurrently (`asyncio.gather` over one `deliver()` call per
  endpoint); one failing subscriber never blocks the others. `emit()` pairs
  each result back to its endpoint with `zip(endpoints, results,
  strict=True)`, so a length mismatch between the two — which would mean a
  delivery got silently dropped or misattributed — raises instead of pairing
  wrong.
- Delivery records are written at most 4 at a time per dispatcher
  (`_RECORD_SLOTS` in `baselith/core/webhooks/dispatcher.py`). The HTTP fan-out
  was already bounded by `WEBHOOK_MAX_CONNECTIONS` and still is; the records it
  produces were not. An outbox batch whose receivers answer quickly finished all
  at once and took one pooled database connection per delivery and per row: with
  50 events and 5 endpoints that filled the pool's waiting queue, so the records
  were refused after the POST had gone out, and the API requests sharing the
  pool were refused with them. HTTP concurrency and the delivery guarantees are
  unchanged.

## SSRF protection

Webhook URLs are attacker-influenced, so before delivery the dispatcher rejects
non-`http(s)` schemes and any host resolving to a loopback, private, link-local,
reserved, or multicast address (cloud metadata endpoints, internal services).
Override only for trusted local development with `WEBHOOK_ALLOW_INTERNAL=true`.

The guard also **pins the connection to the validated IP** to defeat DNS
rebinding: `resolve_pinned_target()` resolves the host once and returns a
`(pinned_url, host)` pair, and the dispatcher POSTs to the pinned IP with `Host`
and TLS `sni_hostname` set to the original hostname. Redirects are not followed
(`follow_redirects=False`), so a `3xx` cannot bounce the delivery to an internal
host.

Both checks come from the shared guard in
[`baselith.core.security.ssrf`](security.md#ssrf-protection):
`WebhookService.register_endpoint()` runs `assert_url_safe()` at registration
time (so an unsafe URL is refused before it is stored), and the dispatcher runs
`resolve_pinned_target()` before every delivery (so a host that has since been
re-pointed at an internal address fails closed). Both raise `SsrfError`.

!!! warning "Deprecated: `baselith.core.webhooks.ssrf`"
    `validate_webhook_url()`, `resolve_pinned_target(url, allow_internal=...)`
    and `WebhookSSRFError` — importable from `baselith.core.webhooks.ssrf` and
    re-exported by `baselith.core.webhooks` — are a compatibility shim,
    **deprecated since 1.0 and removed in 2.0**. Nothing in the framework calls
    them any more.

| Deprecated | Use instead |
| --- | --- |
| `validate_webhook_url(url, allow_internal=x)` | `assert_url_safe(url, SsrfPolicy(allow_internal=x))` |
| `resolve_pinned_target(url, allow_internal=x)` | `resolve_pinned_target(url, SsrfPolicy(allow_internal=x))` from `baselith.core.security.ssrf` |
| `WebhookSSRFError` | `SsrfError` |

The two functions emit a `DeprecationWarning` on every call.
`WebhookSSRFError` does not: it is an alias — the same class object as
`SsrfError`, which is why `except WebhookSSRFError` still catches what the
new API raises — and a warning on the class would fire for every
`SsrfError` the framework raises. Replace the name before 2.0 anyway.

The management API never echoes the guard's reason: a rejected registration
answers a fixed `400 Webhook URL is not an allowed destination.` and the
detail ("resolves to a blocked address 10.0.0.5", "could not resolve host")
goes to the operator log only, so a `webhooks:write` holder cannot use the
endpoint as a DNS/IP oracle for the internal network.

The **delivery records** keep to the same rule. A delivery blocked at dispatch
(a host re-pointed at an internal name since registration) is stored with the
fixed `last_error` code `ssrf_blocked` and nothing else; the guard's wording is
logged (`webhook_delivery_blocked_ssrf`, with the endpoint and tenant) for the
operator. Without this, `GET /webhooks/deliveries` would answer the question
"does this internal name exist, and what does it resolve to?" for anyone able
to register a public hostname and repoint its CNAME. Records written by an
older build still hold the full sentence after `ssrf_blocked:`; every response
that shows a delivery (`GET /webhooks/deliveries` and the replay route) cuts it
back to the code. The other `last_error` values are `http_<status>`, `timeout`
and, for a transport failure, the exception class alone (`ConnectError`): the
message names the address that was tried and why it failed, so it is logged
(`webhook_delivery_attempt_failed`) and not stored.

## Credential headers over plain http {#credential-headers-over-plain-http}

A receiver's token in an endpoint header (`Authorization`, `X-Api-Key`, anything
named `*token*`, `*key*`, `*secret*`, a cookie) must not travel in the clear, so
the shared rule of
[`baselith.core.security.cleartext`](security.md#credentials-in-the-clear)
applies to webhooks:

- **Registration** (`WebhookService.register_endpoint`) raises
  `InsecureCredentialTransportError` (a `ValueError`) when the URL is plain
  `http` to a host that may be public and `headers` carry a credential; the
  management API answers `422` naming the header names. `https` URLs, plain
  `http` without such a header, loopback and cluster-internal names are
  accepted, and with `WEBHOOK_ALLOW_INTERNAL=true` a private address literal is
  too.
- **Dispatch** repeats the check for a record that reached the store before it
  existed: nothing is sent, no retry is spent, and the delivery is recorded
  `failed` with the fixed `last_error` code `insecure_credential_transport`
  (attempts `0`). The check runs before any DNS lookup. There is no setting to
  turn it off.

## Reserved delivery headers

An endpoint's static `headers` are sent with every delivery, but a fixed set of
names belongs to the dispatcher and can never be supplied by a subscriber:
`X-Baselith-Signature`, `webhook-id`, `webhook-timestamp`, `webhook-signature`,
`Host`, `Content-Type`, `Content-Length`, `Transfer-Encoding`, `Connection` and
`User-Agent`
(`baselith.core.webhooks.signing.RESERVED_DELIVERY_HEADERS`, matched case-insensitively).
The three `webhook-*` names are reserved whether or not
`WEBHOOK_STANDARD_HEADERS` is on, so changing the setting never changes which
stored endpoints are legal; an endpoint that sets one of them as its own static
header is rejected at registration, and at send time the stored value is
dropped.
The signature is the receiver's only proof of origin, the framing headers
describe the signed body, and `Host` is the SSRF pin — letting any of them be
overridden would let a tenant forge or strip exactly the guarantees the
subsystem exists to provide.

Enforced twice: registration rejects them (`422` from the management API,
`ValueError` from `WebhookService.register_endpoint`), and at send time the
dispatcher filters endpoint headers against the set before layering its own on
top, so a record that reached the store some other way still cannot win.

## Outbound connection budget

The dispatcher's lazily-built `httpx.AsyncClient` bounds concurrent sockets to
`WEBHOOK_MAX_CONNECTIONS` and runs **without keep-alive**. Deliveries target a
pinned IP with `Host`/SNI set per request, while httpx pools connections by
`(scheme, host, port)` alone — a kept-alive TLS session validated for one
hostname could be handed to a delivery for a different hostname resolving to
the same address (a shared CDN edge). One handshake per delivery is the price
of never mixing them up.

## Configuration

| Variable                              | Default | Description                                    |
| ------------------------------------- | ------- | ---------------------------------------------- |
| `WEBHOOKS_ENABLED`                    | `false` | Master switch for the subsystem                |
| `WEBHOOK_STORE`                       | `memory` | `memory` (process-local) or `postgres` (needs migration 011) |
| `WEBHOOK_TIMEOUT_SECONDS`             | `10`    | Deadline of one delivery attempt (in total)    |
| `WEBHOOK_MAX_CONNECTIONS`             | `20`    | Cap on concurrent outbound delivery sockets    |
| `WEBHOOK_MAX_ATTEMPTS`                | `4`     | Delivery attempts before dead-lettering        |
| `WEBHOOK_RETRY_BACKOFF_SECONDS`       | `1`     | Base backoff (exponential + jitter)            |
| `WEBHOOK_OUTBOX_ENABLED`              | `false` | `publish` queues events in the transactional outbox |
| `WEBHOOK_OUTBOX_POLL_SECONDS`         | `2`     | Seconds between polls when the outbox is empty |
| `WEBHOOK_OUTBOX_BATCH_SIZE`           | `50`    | Rows claimed per poll                          |
| `WEBHOOK_OUTBOX_LEASE_SECONDS`        | `120`   | How long a relay owns a claimed row            |
| `WEBHOOK_OUTBOX_MAX_ATTEMPTS`         | `8`     | Dispatch attempts before a row is parked as dead |
| `WEBHOOK_SIGNATURE_TOLERANCE_SECONDS` | `300`   | Max signature age `verify_signature` accepts when called without `tolerance_seconds`; `0` disables the check |
| `WEBHOOK_STANDARD_HEADERS`            | `false` | Also send `webhook-id`, `webhook-timestamp` and `webhook-signature` ([Standard Webhooks](#standard-webhooks-headers)) |
| `WEBHOOK_ALLOW_INTERNAL`              | `false` | Bypass the SSRF guard (local dev only)         |
| `WEBHOOK_MAX_ENDPOINTS_PER_TENANT`    | `50`    | Per-tenant registration cap                    |
