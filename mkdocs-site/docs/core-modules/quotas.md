---
title: Usage Quotas
description: Persistent per-key request budgets and per-tenant/per-identity USD cost budgets over calendar windows
---

The `baselith/core/quotas` module enforces **persistent usage budgets** over calendar
windows — daily and monthly — at two independent scopes: **per identity** (API
key / user) and **per tenant** (aggregate across all the tenant's members). It is
a distinct layer from the two existing controls:

| Control | Scope | Window |
| ------- | ----- | ------ |
| Rate limiting | requests/identity | rolling minute |
| Cost control | tokens/request | single request |
| **Quotas (identity)** | **requests/identity** | **calendar day & month** |
| **Quotas (tenant)** | **requests/tenant (aggregate)** | **calendar day & month** |
| **Cost budgets (tenant)** | **USD/tenant (aggregate LLM spend)** | **calendar day & month** |
| **Cost budgets (identity)** | **USD/identity (LLM spend)** | **calendar day & month** |

Opt-in via `QUOTAS_ENABLED`; default-off and a no-op until configured.

## Automatic enforcement

`QuotaMiddleware` (`baselith/core/middleware/quota.py`, pure ASGI, registered in the app
factory) enforces both scopes transparently. On every **authenticated** request it
consumes one unit from the caller's identity budget *and* their tenant's aggregate
budget; if either window is exhausted it returns `429` before the route runs,
with `Retry-After` set to the seconds left until that window rolls over
(midnight UTC for daily, the first of the next month for monthly). A quota
store that cannot answer is a `503` with `Retry-After: 5` — the request is
refused, not admitted unmetered. It self-authenticates from the bearer token, so it does not
depend on its position in the stack. A complete no-op unless `QUOTAS_ENABLED`;
unauthenticated requests are not quota-scoped and pass through.

The middleware sees HTTP scopes only. The chat WebSocket therefore meters itself,
**per turn**, with the helpers `consume_quota_turn` / `refund_quota_turn` in the
same module (the same store call, the same refund rule): an over-budget turn is
an `error` frame, not a free message on an open socket. See
[QuotaMiddleware](middleware.md#quotamiddleware).

## How it works

Counters are keyed by `identity:window:period` where `period` embeds the
calendar date (`20260617` / `202606`), so a counter resets naturally when the
window rolls over. Enforcement is **check-then-consume**: both windows are read
first and the request is rejected *without consuming* if either would exceed, so
a rejected request never burns budget.

```python
from baselith.core.quotas import get_quota_manager, QuotaExceededError

manager = get_quota_manager()
try:
    status = await manager.check_and_consume(api_key_id, cost=1)
    # status.windows["daily"].remaining → budget left today
except QuotaExceededError as e:
    # surfaced by the API as 429 quota_exceeded
    ...
```

Tenant budgets use a parallel API keyed under a `tenant:` namespace, and
identity counters live under `id:` (`id:{identity}:{window}:{period}`), so no
identity can alias a tenant aggregate — the identity key used to be the bare
identity, which let a subject named `tenant:acme` share counters with tenant
`acme`. The rename needs no migration: counters are windowed, so each identity
simply starts the current period from zero once, at deploy.

```python
await manager.check_and_consume_tenant(tenant_id, cost=1)
status = await manager.peek_tenant(tenant_id)   # report without consuming
```

### Batched identity + tenant enforcement

`check_and_consume_pair(identity, tenant_id, cost=1)` enforces the identity **and**
tenant windows together in **one atomic step**: the store's
`check_and_incr_many` checks every window and, only if all have room,
increments them — on Redis a single Lua script (one round trip, down from up
to 8 sequential ones). Consumption is all-or-nothing, and because the check and
the increments are indivisible, concurrent requests can no longer all pass a
read and then overshoot the limit together (the previous `MGET` → `INCRBY`
sequence could, by up to the concurrency). The script also sets a TTL on any
counter that lacks one, so a crash can no longer leave a counter without
expiry. `QuotaMiddleware` calls this method on every authenticated request, and
`refund_pair(identity, tenant_id, now=...)` gives the unit back when the
request did no work (see [QuotaMiddleware](middleware.md#quotamiddleware)).

```python
status_pair = await manager.check_and_consume_pair(api_key_id, tenant_id, cost=1)
# raises QuotaExceededError (before consuming) if either window would exceed
```

### Refunds

`refund_pair` gives a unit back through the store's `refund_many` when the
store has one (both built-in stores do): an **existing** counter is
decremented, floored at zero, and keeps its TTL; a **missing** counter is left
missing. On Redis this is one Lua script (`REFUND_LUA`). The previous
`INCRBY -cost` on a window that had expired in between minted a permanent
negative counter with no TTL — free budget forever for that key. A third-party
store without `refund_many` keeps the old `incr_many` path.

Which responses are refunded (`401`/`403`/`404`/`405`/`409`/`429`/`503`, an
idempotency replay) and which stay charged (a `CostControlMiddleware` `429`
after the handler ran) is decided by the middleware — see
[QuotaMiddleware](middleware.md#quotamiddleware).

A `QuotaExceededError` raised inside a request is rendered by the
[error envelope](../api/rest.md#error-envelope) as **429** with code
`quota_exceeded`.

## Limits

Defaults apply to every identity; raise (or lower) them per key at runtime:

```python
from baselith.core.config.quotas import set_key_quota, set_tenant_quota

set_key_quota("partner-key-id", daily=100_000, monthly=2_000_000)
set_tenant_quota("tenant-123", daily=1_000_000, monthly=20_000_000)  # tenant plan
```

A limit of `None`/`0` means **unlimited** for that window (so an unset env never
locks everyone out).

## Tenant USD cost budgets

Request quotas count *calls*; a tenant on an expensive model can still burn an
arbitrary dollar amount inside its request budget. **Tenant cost budgets** cap
the tenant's **cumulative LLM spend in USD** over the same calendar windows.
They are distinct from the per-run [`LoopLimits.budget_usd`](orchestration.md#loopbudget-iteration-cost-token-cap)
cap: that bounds one request; this bounds the tenant's aggregate spend across
all requests. Configure defaults via `QUOTA_TENANT_DAILY_COST_USD` /
`QUOTA_TENANT_MONTHLY_COST_USD` (default `None` = unlimited; requires
`QUOTAS_ENABLED=true`), and override per tenant at runtime:

```python
from baselith.core.config.quotas import get_tenant_cost_overrides, set_tenant_cost_budget

set_tenant_cost_budget("tenant-123", daily=25.0, monthly=400.0)
get_tenant_cost_overrides("tenant-123")   # (25.0, 400.0); (None, None) if unset
```

### Post-paid metering, not check-then-consume

The cost of an LLM call is known only **after** it returns, so unlike request
quotas this cannot be check-then-consume. Instead the manager splits booking
from enforcement:

- `record_tenant_cost(tenant_id, usd)` — books spend against the tenant's
  daily and monthly windows **after** each call. Never raises for budget
  reasons (the money is already spent).
- `check_tenant_cost_budget(tenant_id)` — raises `CostBudgetExceededError`
  when recorded spend has reached a window limit; enforced **before** the
  next call. One over-budget call can therefore complete — the tenant is cut
  off at the next one, which is the correct trade-off for post-paid metering.
- `peek_tenant_cost(tenant_id)` — reports per-window `TenantCostStatus`
  (`limit_usd`, `used_usd`, `remaining_usd`) without consuming anything.

```python
from baselith.core.quotas import get_quota_manager
from baselith.core.quotas.manager import CostBudgetExceededError

manager = get_quota_manager()
try:
    await manager.check_tenant_cost_budget("tenant-123")
except CostBudgetExceededError as e:
    print(e.tenant_id, e.window, e.limit_usd, e.used_usd)

await manager.record_tenant_cost("tenant-123", 0.0042)
status = await manager.peek_tenant_cost("tenant-123")
print(status.windows["daily"].remaining_usd)
```

Counters live under a `tenant:<id>:cost` prefix (never colliding with request
counters) and are stored as **integer micro-dollars**, so the store's atomic
integer increments (`INCRBY`) stay exact — no float drift across workers. No
counters are written for tenants with no cost limits configured, so the
feature adds zero store traffic until a budget exists.

The engine itself lives in `baselith/core/quotas/cost_budgets.py` (`CostBudgetMixin`,
mixed into `QuotaManager`), with the shared calendar-window helpers
(`QuotaWindow`, period ids, TTLs) in `baselith/core/quotas/windows.py` — both split out
of `manager.py` for the 500-line cap. `baselith.core.quotas.manager` remains the
compatibility import path: `CostBudgetExceededError`, `CostWindowStatus`,
`TenantCostStatus`, and `QuotaWindow` are re-exported there (and from the
`baselith.core.quotas` package root), so existing imports keep working.

### Automatic enforcement in the LLM service

`baselith/core/quotas/cost_enforcement.py` is the ambient seam wired into
[`LLMService`](services.md#cost-control) on **all five** generation paths:
plain generation (`_generation.py`), streaming (`_streaming.py`), stream events
(`stream_events.py`), the [message API](messages.md) (`message_runtime.py`) and
structured output (`structured.py`).

- `enforce_tenant_cost_budget(model=...)` gates each call **before** any
  provider spend (at stream start for streaming);
  `record_usage_cost(model, usage)` books the call's real USD cost afterwards
  (for streaming, when the stream ends, also when the caller closes it or
  disconnects: [Interrupted streams](services.md#interrupted-streams)), pricing the whole four-bucket `Usage` record so
  a cache read is billed at its own tier.
- The tenant is resolved from the ambient context
  (`baselith.core.context.get_tenant_or_default()`), same as tenant request quotas —
  no plumbing through call sites. When an ambient user id is bound
  (`baselith.core.context.get_current_user_id()`), the same gate and booking also
  apply to that identity's [budget](#identity-usd-cost-budgets): tenant
  **and** identity budgets both enforce.
- Both helpers **fail open on infrastructure errors** by default (with
  `ORCHESTRATOR_TENANT_BUDGET_ON_ERROR=closed`, which the `enterprise-secure`
  [profile](orchestration.md#run-policy) sets, the check before a call raises
  `CostBudgetUnavailableError` and the call is not made): a quota-store outage
  degrades to unmetered service with a warning, never to an outage of its
  own. The budget rejection itself (`CostBudgetExceededError`) always
  propagates. On the generation path the LLM span records
  `gen_ai.baselith.error=tenant_cost_budget_exceeded`; on the streaming path
  the gate runs before the span's error handling, so the rejection propagates
  without that attribute.

### Unknown-model pricing {#unknown-model-pricing}

`BASELITH_UNKNOWN_MODEL_COST_POLICY` decides how a call to a model absent from
the pricing table is priced:

| Value | Behaviour |
| --- | --- |
| `charge` *(default)* | Bills `UNKNOWN_PRICE`, so a missing entry stays visible in cost dashboards instead of silently billing $0. An embedding model bills `UNKNOWN_EMBEDDING_PRICE`, the dearest embedding rate in the table. |
| `zero` | Treats the call as free — a self-hosted model with no meaningful USD cost. |
| `reject` | Raises `UnknownModelCostRejected` instead of billing anything. |

A **locally-served** model never reaches this policy. Its id is namespaced by
provider (`ollama/llama3.2`, via `baselith.core.models.pricing.qualified_model_id`) and
priced at zero, because self-hosted inference is capacity-bound rather than
price-bound. Before that, a bare local tag had no pricing row and was therefore
treated as unknown: under the default `charge` policy a 4k-token turn on a
self-hosted 7B "cost" `UNKNOWN_PRICE`'s 100 $/M — spend that never happened,
and enough to abort a run with a `budget_usd` cap. Tokens are still metered, so
a run cannot escape its token cap by moving to a local model, and a local
endpoint fronting a paid model can be priced with an explicit row for its
qualified id.

The `reject` wording is now literally true, because the policy is applied at a
genuine **pre-call gate**: passing `model=` to `enforce_tenant_cost_budget()`
runs the check before the provider is called, so an unpriceable call is refused
while refusing it still costs nothing.

`UnknownModelCostRejected` is deliberately raised **outside** the fail-open
guard — a configured refusal to run a call is a decision, not an infrastructure
failure, and swallowing it would run exactly the call the operator asked to
block.

!!! note "The post-call booking cannot honour `reject`, and does not try"
    `record_usage_cost()` runs *after* the provider has answered and been paid.
    Raising there would destroy a completed generation the user already owes
    money for, so an unpriced model under `reject` is a "don't meter" on that
    path. The policy is enforced where it can actually hold — the gate above.

## Identity USD cost budgets

The same engine also caps a **single identity's** (API key / user) cumulative
LLM spend, independent of the tenant aggregate — one heavy user inside an
otherwise healthy tenant can be bounded on their own. Configure defaults via
`QUOTA_IDENTITY_DAILY_COST_USD` / `QUOTA_IDENTITY_MONTHLY_COST_USD` (default
`None` = unlimited; requires `QUOTAS_ENABLED=true`), override per identity at
runtime, and use the mirrored manager API — identical post-paid semantics,
counters under an `identity:<id>:cost` prefix:

```python
from baselith.core.config.quotas import get_key_cost_overrides, set_key_cost_budget
from baselith.core.quotas import get_quota_manager

set_key_cost_budget("partner-key-id", daily=5.0, monthly=80.0)
get_key_cost_overrides("partner-key-id")  # (5.0, 80.0); (None, None) if unset

manager = get_quota_manager()
await manager.check_identity_cost_budget("partner-key-id")  # gate the next call
await manager.record_identity_cost("partner-key-id", 0.0042)  # book after it
status = await manager.peek_identity_cost("partner-key-id")
print(status.windows["daily"].remaining_usd)
```

Enforcement is automatic through the same
[LLM-service seam](#automatic-enforcement-in-the-llm-service): when an ambient
user id is bound, each call is gated against the identity budget *and* the
tenant budget, and its real cost is booked against both. Without a bound user
(background jobs, unauthenticated surfaces), only the tenant budget applies.

## Configuration

| Variable                  | Default  | Description                              |
| ------------------------- | -------- | ---------------------------------------- |
| `QUOTAS_ENABLED`               | `false`  | Master switch                            |
| `QUOTA_DAILY_REQUESTS`         | unlimited| Default daily request budget per identity |
| `QUOTA_MONTHLY_REQUESTS`       | unlimited| Default monthly request budget per identity |
| `QUOTA_TENANT_DAILY_REQUESTS`  | unlimited| Default daily request budget per tenant (aggregate) |
| `QUOTA_TENANT_MONTHLY_REQUESTS`| unlimited| Default monthly request budget per tenant (aggregate) |
| `QUOTA_TENANT_DAILY_COST_USD`  | unlimited| Default daily USD cost budget per tenant (aggregate LLM spend) |
| `QUOTA_TENANT_MONTHLY_COST_USD`| unlimited| Default monthly USD cost budget per tenant (aggregate LLM spend) |
| `QUOTA_IDENTITY_DAILY_COST_USD`  | unlimited| Default daily USD cost budget per identity (API key / user) |
| `QUOTA_IDENTITY_MONTHLY_COST_USD`| unlimited| Default monthly USD cost budget per identity (API key / user) |
| `QUOTA_BACKEND`                | `redis`  | `redis` (shared across workers) or `memory` |

## Storage

`QuotaStore` is a pluggable Protocol. `RedisQuotaStore` (`INCRBY` + `EXPIRE`)
shares counters across workers and bounds stale keys with a TTL anchored to the
window's first request; `InMemoryQuotaStore` is the single-process default and
the fallback when Redis is unavailable. The protocol also exposes batched
`get_many` (Redis `MGET`) and `incr_many` (pipeline) operations. Both built-in
stores additionally implement `check_and_incr_many` — the atomic
check-all-then-increment-all (`CHECK_AND_INCR_LUA` on Redis) that
`check_and_consume` and `check_and_consume_pair` use; a third-party store
without it falls back to read-then-increment, which is not atomic across
workers.

`InMemoryQuotaStore` keeps one key per identity per window per period, so
under rotating identities it would grow forever; it is capped at **50 000**
entries (`InMemoryQuotaStore.MAX_ENTRIES`), past which the oldest keys — in
insertion order, the stalest windows — are evicted. Use the Redis backend for
multi-worker correctness.
