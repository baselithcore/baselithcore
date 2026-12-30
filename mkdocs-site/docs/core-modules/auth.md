---
title: Authentication & Authorization
description: Identity management and access control system
---

The `baselith/core/auth` module provides a secure, flexible system for managing user identity and controlling access to system resources. It supports JWT-based authentication, API key validation, and Role-Based Access Control (RBAC).

## Architecture

The authentication system is built around three main components:

1. **AuthManager**: The high-level orchestrator that handles login, token generation, and verification.
2. **JWTHandler**: Manages the creation, decoding, and blacklist validation of JSON Web Tokens.
3. **Security Middleware**: Intercepts incoming HTTP requests to enforce authentication and **distributed rate limits** via Redis.
4. **APIKeyValidator**: Manages API key registration, validation, and **expiration**.

```mermaid
graph TD
    Client[Client Request] --> Middleware[Security Middleware]
    Middleware --> Manager[AuthManager]
    Manager --> JWT[JWTHandler]
    Manager --> DB[(User Database)]
    JWT --> Redis[(Redis Blacklist)]
```

`JWTHandler` is assembled from focused private modules rather than one file, so
each concern can be read (and reviewed) on its own:

| Module | Responsibility |
| --- | --- |
| `baselith.core.auth.jwt` | `JWTHandler` itself: construction, the **verification** path (decode → blacklist → family → epoch), revocation, rotation and the short-lived in-process verify cache. |
| `baselith.core.auth._jwt_issue` | `TokenIssuanceMixin` — **minting**: assembling the claim set for access and refresh tokens and handing it to the key ring. Never touches Redis. |
| `baselith.core.auth._jwt_keys` | `JWTKeyRing` — signing/verification key material, `kid` selection, algorithm safety. |
| `baselith.core.auth._jwt_claims` | The reserved-claim set and the `extra_claims` sanitizer. |
| `baselith.core.auth._token_epoch` | `TokenEpochMixin` — per-user token epochs for bulk invalidation, and the bump timestamp that dates them for tokens carrying no epoch. |
| `baselith.core.auth._jwt_rotation` | `RefreshRotationMixin` — refresh-token **rotation**: atomic single-use consumption, epoch binding and the absolute lifetime. Also `issue_refresh_token`. |
| `baselith.core.auth.oidc` | `OIDCVerifier` — federated verification (JWKS lifetime, discovery, local revocation); its helpers are `_oidc_claims` (claim → identity mapping), `_oidc_http` (https and size rules), `_oidc_jwks` (the stale-while-revalidate JWKS cache) and `_oidc_revocation` (the deny-list). |

The public surface is unchanged: `create_token`, `create_refresh_token`,
`verify_token`, `revoke_token` and `rotate_refresh_token` are all methods on
`JWTHandler`, imported as `from baselith.core.auth import JWTHandler`.

---

## Authentication Flow

### Token Generation

When a user authenticates, the system generates a pair of tokens:

- **Access Token**: Short-lived token for API requests. Lifetime is `SecurityConfig.access_token_lifetime` — default `3600` s (1 h), env `AUTH_ACCESS_TOKEN_LIFETIME` (legacy alias `AUTH_SESSION_LIFETIME`), floor 60 s.
- **Refresh Token**: Long-lived token for obtaining new access tokens — 7 days per token, the `JWTHandler` constructor default `refresh_lifetime=604800`; `AuthManager` does not pass it through, so there is no settings knob for it. A *lineage* of rotated refresh tokens is bounded separately: `JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS` (default `30`, `0` disables) caps how long one login can keep being rotated. BaselithCore implements **Refresh Token Rotation**, where using a refresh token consumes it and issues a new pair.

### Token Rotation Flow

1. Client sends a valid `refresh_token`.
2. `AuthManager` verifies it (never from the short verify cache), checks the lineage has not reached its absolute lifetime, and checks the token against the user's current [epoch](#invalidating-tokens-you-do-not-hold).
3. It **consumes** the token's `jti` with one atomic set-if-absent write (`SET NX EX`). Two concurrent rotations of one token cannot both win: the loser is treated as a replay and the whole [family is revoked](#refresh-token-family-revocation).
4. A new `access_token` and `refresh_token` are returned. Both carry the epoch read in step 2 (`tv`), so a later "sign out everywhere" ends them too, and the refresh token keeps the lineage's login time (`family_iat`).
5. If a leaked refresh token is reused, the rotation fails as the token is already consumed, protecting the account.

Roles are **carried** across rotation, not re-read: the framework owns no user
store, so there is nothing here to ask whether a role was withdrawn. Apply a role
change by calling `revoke_user_tokens`: the next rotation then fails and the user
signs in again through a login that consults your store. Explicit `scopes` are not
carried (the refresh token has no field for them; the rotated access token derives
its scopes from its roles).

Issue the refresh token that starts a lineage with the async
`await handler.issue_refresh_token(user_id, roles, tenant_id)`, which stamps the
user's current epoch the way `AuthManager.create_token` does for access tokens. The
synchronous `create_refresh_token(..., token_epoch=None)` still works, but a token
minted without an epoch is covered only by the weaker rule below.

### Token Verification

For every request, the `AuthManager` verifies:

1. **Signature**: The token was signed by a key this deployment accepts — `SECRET_KEY`, or the `JWT_KEYS` entry named by the token's `kid` header.
2. **Expiration**: The token has not expired. The `exp` claim is **required** — a token without it (which would never expire and could never be blacklisted) is rejected as invalid.
3. **Blacklist**: The token's unique identifier (`jti`) is not present in the Redis blacklist.
4. **Issuer** (`iss`): If `JWT_ISSUER` is configured (it defaults from `APP_BASE_URL`), only tokens issued by that issuer are accepted.
5. **Audience** (`aud`): If `JWT_AUDIENCE` is configured (it defaults from `APP_BASE_URL`), only tokens intended for that audience are accepted.
6. **Strict mode** (`JWT_STRICT_VALIDATION`): rejects any token missing the `aud` or `iss` claims, regardless of handler configuration. Enabled automatically once `AUTH_REQUIRED=true` and both claims resolve.

A verification that misses the short in-process cache reads its whole revocation state (the `jti` blacklist, the refresh-family blacklist and the user epoch, whichever the token needs) in **one** Redis `MGET`, not one read per key. Any failure of that read refuses the token and caches nothing. See [Revocation staleness bound](#revocation-staleness-bound) for what the cache may serve.

!!! tip "Multi-service environments"
    Configure `JWT_ISSUER` and `JWT_AUDIENCE` when running multiple services to prevent a token issued for service A from being accepted by service B. For multi-region deployments, also set `JWT_STRICT_VALIDATION=true` to enforce both claims.

### Access-token lifetime

The access-token lifetime is configurable via `AUTH_ACCESS_TOKEN_LIFETIME` (seconds; the historical alias `AUTH_SESSION_LIFETIME` is also accepted), defaulting to `3600` (1 hour). Because a short access TTL is the primary compensating control for stateless JWTs (RFC 9700 §2.1), operators should tune this to their risk tolerance — the value governs the real `exp` claim on issued tokens, not merely an advertised expiry.

For bounded, one-off tokens (for example a delegated "act-as" token), pass the first-class `lifetime` parameter to `AuthManager.create_token(..., lifetime=<seconds>)` / `JWTHandler.create_token(..., lifetime=<seconds>)`. This is the **only** channel that shortens a token: `exp` is a reserved claim and is stripped from any caller-supplied `extra_claims`, so smuggling `exp` there is a silent no-op. The per-call `lifetime` overrides the configured default; values are clamped to at least 1 second.

### Signing-key handling & algorithm safety

- **Wrapped secret**: `JWTHandler` accepts the signing key as `str | SecretStr`.
  `AuthManager` passes it as a `SecretStr` and the plaintext is unwrapped only
  inside the handler, so the key does not leak through `repr()`/tracebacks/Sentry
  frames on the way in.
- **`none` algorithm rejected**: constructing a `JWTHandler` with the `none`
  (or empty) algorithm raises `ValueError`. The `none` algorithm disables
  signature verification — the classic JWT downgrade attack — so it is never
  permitted regardless of caller input.

### Key rotation without logging everyone out

A single shared secret carries two costs that only surface once you operate the
system: with HMAC, **every service that can verify a token can also mint one**,
and **rotating the key invalidates every live session at once** — so in practice
it never gets rotated.

A *key ring* (`baselith.core.auth._jwt_keys.JWTKeyRing`) removes both. Verification
accepts any key in the ring, chosen by the token's `kid` header, while signing
uses exactly one:

| Variable | Default | Description |
| --- | --- | --- |
| `JWT_KEYS` | *(unset)* | Verification key ring, `kid1=key1,kid2=key2`. PEM material may use `\n` escapes. |
| `JWT_ACTIVE_KID` | *(unset)* | Which ring entry signs new tokens. Required when `JWT_KEYS` lists more than one — otherwise the choice would be arbitrary. |
| `JWT_SIGNING_KEY` | *(unset)* | Private key for asymmetric signing (`EdDSA`/`RS256`/`ES256`). Omit on a verify-only service: the process then **refuses to mint** tokens rather than silently falling back to the shared secret and producing tokens nobody in the fleet can verify. |

The ring is held as a `SecretStr` on `SecurityConfig` (`jwt_keys`): under
HS256 — the default algorithm — every ring entry is a signing-capable shared
secret, so the whole ring is redacted from `repr()`, `model_dump()` and Sentry
frames exactly like `SECRET_KEY` and `JWT_SIGNING_KEY`. `parse_key_map`
accepts `str | SecretStr | None` directly, so the plaintext ring never has to
transit a caller-held variable.

Rotating a key is three steps, each individually safe:

1. Add the new key while still signing with the old —
   `JWT_KEYS=old=<current>,new=<new>` and `JWT_ACTIVE_KID=old`. Every process
   now *accepts* both.
2. Once every process has restarted, switch signing: `JWT_ACTIVE_KID=new`.
   Tokens already in flight still verify against `old`.
3. After the longest token lifetime has elapsed, drop the old key:
   `JWT_KEYS=new=<new>`.

Skipping step 1 is exactly what makes a naive rotation log everyone out.

**Retiring `SECRET_KEY` itself.** The three steps rotate the key that *signs*.
While a ring is configured, a token carrying **no `kid`** (minted before the ring,
or by a peer on the old config) is still verified against `SECRET_KEY` and every
ring entry, so a `SECRET_KEY` that leaked keeps minting accepted tokens after you
have rotated. Retire it as a fourth step:

1. Once the tokens minted before the ring have expired (one access lifetime for
   access tokens, `JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS` for refresh tokens), set
   `JWT_ACCEPT_LEGACY_SECRET_KEY=false`. From then on a ring refuses **every**
   kid-less token (`InvalidTokenError`, logged as `jwt_verification_failed`), and
   `SECRET_KEY` verifies nothing unless you also list it in `JWT_KEYS`. Replace
   `SECRET_KEY` with a fresh value afterwards if you wish: it only has to satisfy
   the 32-character floor.

The default is `true` (today's behaviour). With a ring configured and the flag
still on, production startup logs a `jwt_ring_accepts_legacy_secret_key` WARNING
that names the variable. The flag has no effect without a ring, or under an
asymmetric algorithm (the HMAC secret is never a verification candidate there).

Every HMAC ring entry must be at least **32 characters** — the floor `SECRET_KEY`
already has, because under HS256 each entry can sign a token this deployment
accepts. A shorter entry raises `ValueError` when the handler is built (startup),
naming the `kid` and never the value. Asymmetric rings hold public keys and have
no such floor.

Tokens minted before a ring was configured carry no `kid`; they are tried
against every key in turn, so introducing the ring breaks nothing in flight.
A token naming a `kid` the configured ring does **not** contain is a hard
reject (`InvalidTokenError`) — after a rotation drops a key, tokens still
naming it must not be silently adjudicated against the active key or the
deployment secret, which would degrade the ring's isolation without a signal.
On a ringless deployment a `kid` label is ignored and verification uses the
deployment secret, so a rolling deploy that introduces the ring keeps
labelled tokens from upgraded peers verifiable on old processes.
An **expired** token still reports expiry rather than an invalid signature —
trying more keys cannot change that verdict, and reporting it as a key problem
would send operators hunting the wrong thing.

Under an **asymmetric** algorithm the HMAC deployment secret is excluded from
the candidate set (PyJWT raises `InvalidKeyError` for it, which is not an
`InvalidTokenError`), and any `InvalidKeyError` from a key/algorithm mismatch
is normalized to `InvalidTokenError` — so an unverifiable token always
surfaces as a `401` auth failure, never a `500`.

### Binding tokens to their deployment

`JWT_ISSUER` and `JWT_AUDIENCE` now default from `APP_BASE_URL` when it is set,
and `JWT_STRICT_VALIDATION` turns **on by itself** once `AUTH_REQUIRED=true` and
both claims resolve — at that point every token carries them, so requiring them
costs nothing.

This matters because, left unset, `verify_token` checks neither claim: a token
minted by *any* deployment sharing `SECRET_KEY` verifies here. Staging tokens
working in production is the failure it prevents, and it is invisible until
someone notices. With no `APP_BASE_URL` there is nothing honest to default to
(a constant would make every environment identical again, which is the bug).

**In production with `AUTH_REQUIRED=true`, an unbound perimeter now refuses to
start**: the boot aborts with remediation instructions (set `APP_BASE_URL`, or
`JWT_ISSUER` + `JWT_AUDIENCE` explicitly). A deployment that consciously
accepts the risk — single environment, unique secret — can opt out with
`BASELITH_ALLOW_UNBOUND_JWT=true`, which downgrades the refusal to a startup
warning. Outside production, or with auth disabled, the check warns only.

### Invalidating tokens you do not hold

Blacklisting a `jti` requires having the token. The cases that matter most are
the ones where you do not: disabling an account, changing a password after a
compromise, "sign out everywhere". Those revoke the *refresh* token, but every
access token already minted stays valid until it expires — a short TTL bounds
that window, it does not close it.

Each user has a **token epoch**: a counter every token records under the `tv`
claim, checked at verification. Bumping it invalidates that user's entire token
population at once, without enumerating a single token:

```python
manager = ServiceRegistry.get(AuthManager)
if not await manager.revoke_user_tokens(user_id):
    # The epoch store was unreachable — the tokens are STILL LIVE. Do not
    # report the sessions as ended.
    ...
```

The counter lives in Redis, not the database, because it is read on the
verification path where a database round-trip would be both slow and a new hard
dependency. Three consequences worth knowing:

- **A wiped Redis fails closed.** Counters reset to zero, tokens minted under a
  higher epoch no longer match, and everyone signs in again. That is the right
  direction for a security control — the alternative would resurrect exactly the
  sessions a bump was meant to end.
- **Reads degrade open, writes report failure.** If the store is unreachable
  while *minting*, the token is issued without epoch protection rather than not
  at all; a failed *bump* returns `False` so the caller never reports a
  sign-out that did not happen.
- **`tv` is a reserved claim**, stripped from caller-supplied `extra_claims` —
  otherwise a caller could opt a token out of the invalidation the claim exists
  to enforce.

**Refresh tokens carry the epoch too**, and so does every token a rotation mints,
so a stolen refresh token stops rotating after `revoke_user_tokens` and the access
token it would have minted cannot outlive the next bump.

Tokens minted before epochs existed carry no `tv`:

- an **access** token without one is accepted unchanged: rejecting them would sign
  out every active user on deploy, and their own expiry closes the gap within one
  access-token lifetime;
- a **refresh** token without one lives for days, so it degrades safely instead:
  while the user's epoch is still the initial value (never bumped) it keeps
  working until it expires; once the user has been bumped it is refused if it was
  minted before the bump, judged by its `iat` against the timestamp each bump now
  records (`{cache_prefix}:jwt_user_revoked_at:{user_id}`). A token minted after
  the bump by a caller that does not stamp `tv` is not locked out. If the
  timestamp is missing (a bump that could not record it) the token is refused,
  and `revoke_user_tokens` reports `False` in that case so the caller retries.

The same timestamp is what ends **federated** (OIDC) sessions: see
[Revoking a federated token](#revoking-a-federated-token).

---

## Token Blacklisting

To support secure logout and incident response, BaselithCore implements a **Redis-backed token blacklist**.

When a token is revoked (e.g., during logout):

1. The token's `jti` (JWT ID) and expiration time are extracted.
2. The `jti` is stored in Redis with a TTL matching the token's remaining life.
3. Subsequent verification attempts for this token will fail immediately.

!!! important "Redis dependency — fails closed"
    Token blacklisting requires an active Redis connection, and there is no
    setting that relaxes this. `verify_token` issues the `jti` blacklist,
    family blacklist and user-epoch reads concurrently; a Redis error on the
    blacklist reads **propagates**, `AuthManager._verify_bearer` treats it like
    any other verification failure and resolves the bearer to the anonymous
    identity, so protected routes answer **401** while Redis is down. Two
    deliberate exceptions: a verification still held in the in-process cache
    (≤5 s) keeps working, and the per-user **epoch** read degrades to "no
    epoch" instead of raising (`baselith/core/auth/_token_epoch.py`) so token *minting*
    never blocks on the cache. The API-key denylist (`baselith/core/auth/api_keys.py`)
    is governed by its own setting instead — see
    [`API_KEY_REVOCATION_FAIL_MODE`](#api-key-revocation-on-a-denylist-outage)
    below.

!!! note "Already-expired tokens"
    `revoke_token` only blacklists tokens that still have remaining lifetime (`exp > now`). Tokens that are already expired are intentionally **not** added to the blacklist because `verify_token` always runs standard JWT expiration verification (`verify_exp=True`) before consulting the blacklist, so an expired token is rejected before the blacklist check. This avoids storing zero-TTL entries that Redis would immediately evict.

!!! note "In-process verify cache vs. revocation"
    `verify_token` caches a successful verification in-process for a short window (≤5 s, never past the token's `exp`) to skip the signature decode and the Redis blacklist round-trip on repeat requests. `revoke_token` evicts the local entry immediately, so revocation is instant within the same worker; across other workers the blacklist takes effect after at most the cache window. The cache is a **bounded LRU** (8192 entries) — a burst of distinct valid tokens (rotation or token spray) cannot grow it without limit; the oldest entries are evicted at the cap.

### API key revocation on a denylist outage

The API-key path (`baselith/core/auth/api_keys.py`) has its own shared **Redis
denylist**, separate from the JWT blacklist above — used only when the
deployment declares a Redis cache backend (`CACHE_BACKEND=redis`) — and its own
policy for what to do when that denylist cannot be read:
`SecurityConfig.api_key_revocation_fail_mode` (env
`API_KEY_REVOCATION_FAIL_MODE`, default `closed`).

- **`closed`** (the default) treats the key as revoked on a Redis read
  failure — the same rejection the validator already returns for an unknown
  key — so a revocation performed on another worker survives a cache outage.
- **`open`** trusts process-local state instead, which was this method's only
  behavior before this setting existed: convenient, but it means anyone able
  to make Redis unreachable un-revokes every key revoked elsewhere for the
  duration.

No denylist backend at all — `CACHE_BACKEND` is anything other than `redis`
(the default is `local`) — is a different case: single-node, process-local
revocation by deployment choice. No Redis client is built, `revoke_key` drops
the key from this process only, and the fail mode does not apply, so every
configured key keeps working without a reachable Redis. The decision follows
the declaration, not reachability: the Redis client connects lazily, so "could
not reach Redis" is only ever observed on the first denylist read. With
`CACHE_BACKEND=redis` declared, a Redis that is down (or a client that cannot
even be built) is an outage and resolves per the fail mode above — `closed`
rejects every key until Redis is back.

### Revocation staleness bound

Three answers are remembered in process so that a request does not cost a Redis
round trip each: "this API key is not on the denylist", "this local JWT
verified", and "this OIDC token verified". **One** setting bounds all three:
`AUTH_REVOCATION_CACHE_SECONDS` (default `5`, maximum `5`, `0` disables).

| Case | Behaviour |
| --- | --- |
| Revoked on **this** worker (`revoke_key`, `revoke_token`, `revoke_user_tokens`, `OIDCVerifier.revoke_token` / `revoke_user`) | The entry is evicted at once, and a verification already in flight when the revocation ran does not store its (now stale) answer. |
| Revoked on **another** worker, or written straight into Redis | Seen here after at most `AUTH_REVOCATION_CACHE_SECONDS`. This is the whole of the staleness. |
| The read fails (Redis down, timeout) | **Never remembered.** The fail mode is the one it always was (`API_KEY_REVOCATION_FAIL_MODE`, the blacklist's fail-closed refusal), and the very next request asks Redis again. |
| The key is on the denylist / the token is refused | Never remembered: every request is read again, so a reinstated key works at once. |
| The token's own `exp` | Nothing is served past it. |

The entries are keyed on a digest of the credential, never on the credential,
and are bounded (a registered API key set, 8192 verified tokens). Set the
variable to `0` where a revocation must reach every worker on the very next
request and the extra Redis read per request is acceptable.

### Refresh-token family revocation

Refresh tokens rotate: consuming one blacklists it and issues a fresh pair.
Since the 2026-07 pass, every refresh token also carries a reserved `family`
claim — the `jti` of the first token in its rotation lineage — and reuse of a
**blacklisted** refresh token triggers family revocation (RFC 9700 §4.14.2):

1. A stolen refresh token is rotated by the thief; the victim's copy is now
   blacklisted.
2. When the victim (or the thief, again) presents the consumed token,
   `verify_token` recognizes the reuse and writes
   `{cache_prefix}:jwt_family_blacklist:{family}` to Redis (`cache_prefix`
   is `RedisCacheConfig.cache_prefix`, default `baselithcore:cache`; TTL =
   refresh lifetime — no descendant can outlive that window).
3. Every descendant in the lineage — including the thief's freshly rotated
   token — is rejected with *"Token family has been revoked"*.

Consumption is atomic: the rotation writes the `jti` with `SET NX EX`, so two
simultaneous rotations of one token cannot both succeed. Before, the token was
checked and *then* written, and both callers walked away with a valid descendant
without reuse detection ever firing. The loser of the race is a replay by
definition and revokes the family exactly as a late reuse does. A Redis that cannot
record the consumption fails the rotation (no tokens rather than tokens whose
single use was never recorded).

`family` is a **reserved claim**: caller-supplied `extra_claims` cannot graft
a token onto (or detach it from) another lineage. So is `family_iat`, the
lineage's login time: rotation refuses once `now - family_iat` reaches
`JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS`, and a new refresh token's `exp` never
exceeds `family_iat` plus that cap. Legacy refresh tokens minted before the claims
keep rotating, start a fresh family on first rotation, and are measured from their
own `iat`. Access-token verification performs no family lookups (no added latency).

---

## Role-Based Access Control (RBAC)

BaselithCore uses the `AuthRole` enum (`baselith/core/auth/types.py`) to control access to API endpoints and internal services:

| Role        | Description                                                                 |
| ----------- | --------------------------------------------------------------------------- |
| `anonymous` | Unauthenticated caller; what `AuthManager.authenticate` returns on failure. |
| `user`      | Basic chat and query capabilities.                                          |
| `admin`     | Full system access, including configuration and user mgmt.                  |
| `service`   | Service-to-service auth; also satisfies `job`-only routes.                  |
| `guest`     | Read-only access to dashboards.                                             |
| `job`       | Automated job/scheduler access.                                             |
| `scoped`    | Pure capability identity: grants nothing by itself, authorization comes only from the explicit scopes attached to it (least-privilege scoped API keys). Never promoted to another role. |

### Enforcing Roles

You can enforce role requirements in FastAPI routes using the `enforce_auth` utility:

```python
from baselith.core.middleware.security import SecurityManager

security = SecurityManager()

@app.get("/admin/stats")
async def get_stats(request: Request):
    # Only admins allowed, with a distributed rate limit of 10 req/min
    await security.enforce_auth(
        request,
        allowed_roles={"admin"},
        limit_per_minute=10
    )
    return {"status": "ok"}
```

### API Key Expiration

API keys can be registered with an optional `expires_at` timestamp. The `APIKeyValidator` automatically rejects keys that are past their expiration date.

```python
from datetime import datetime, timedelta, timezone
from baselith.core.auth.manager import get_auth_manager

auth = get_auth_manager()
expires = datetime.now(timezone.utc) + timedelta(days=30)

auth.api_keys.register_key(
    api_key="sk-test-123",
    user_id="service-account",
    expires_at=expires
)
```

---

## Capability Scopes (fine-grained authorization)

Roles are coarse. For least-privilege access — "this key may only publish to
webhooks, nothing else" — BaselithCore layers **capability scopes** on top of
roles. A scope is a `resource:action` string (e.g. `chat:write`,
`webhooks:write`, `tenants:manage`). The grammar and the default role→scope map
live in `baselith/core/auth/scopes.py`.

### Grammar

| Form           | Meaning                                   |
| -------------- | ----------------------------------------- |
| `chat:write`   | Exact capability                          |
| `chat:*`       | Every action on the `chat` resource       |
| `*`            | Superuser — every scope (held by `admin`) |

The capabilities an identity actually carries are the **union** of the scopes
implied by its roles (`ROLE_SCOPES`) and any explicit scopes attached to it (a
scoped API key or a JWT `scopes` claim). Explicit grants can only *add*
capability — they never subtract what a role already implies. This makes the
whole feature **additive and backward compatible**: an identity that carries
only roles keeps exactly the access it had before.

A **scoped** identity (role `scoped`: a least-privilege API key, or an RFC 8693
delegation narrowed to explicit scopes) carries *only* its explicit grants, and
every data-plane route names the capability it needs through
`require_scope(...)` (`baselith/core/middleware/scope_gate.py`): the role gate
runs first, then a scoped identity must hold the scope. Chat, streaming chat,
the chat WebSocket and `POST /agent/async` need `chat:write`;
`GET /agent/status/{task_id}` needs `chat:read`; `POST /feedback` needs
`feedback:write`. A key minted for `webhooks:read` therefore cannot drive the
agent loop. Role-based identities are adjudicated by the role gate alone, as
before. A new route that admits `scoped` callers must declare its scope the
same way — stopping at `require_user` hands a scoped key the whole route.

### Default role → scope map

| Role        | Scopes                                                      |
| ----------- | ---------------------------------------------------------- |
| `admin`     | `*` (all)                                                  |
| `service`   | `chat:*`, `memory:*`, `feedback:*`, `knowledge:*`, `webhooks:*`, `metrics:read`, `mcp:invoke` |
| `user`      | `chat:read/write`, `memory:read/write`, `feedback:write`, `knowledge:read`, `metrics:read`, `mcp:invoke` |
| `job`       | `chat:read/write`, `memory:read`, `knowledge:read`, `metrics:read`, `mcp:invoke` |
| `guest`     | `chat:read`, `metrics:read`                                |
| `anonymous` | *(none)*                                                   |
| `scoped`    | *(none — a scoped key is authorized solely by its explicit grants)* |

Control-plane scopes (`keys:manage`, `flags:manage`, `dlq:manage`,
`tenants:manage`, `plugins:manage`, `privacy:manage`, `compliance:manage`) are
reserved for `admin` (via `*`) or an explicit grant.

!!! note "`mcp:invoke` — reaching the MCP surface"
    `mcp:invoke` gates the Streamable HTTP MCP endpoint (`tools/list`,
    `tools/call`, `resources/read`, `prompts/get`) via
    `MCP_HTTP_REQUIRED_SCOPE`. It is a capability of its own so a key minted for
    an unrelated resource cannot reach the whole tool catalog. The four roles
    above carry it by default, so role-based identities see no change; a
    least-privilege **scoped key** and the read-only **`guest`** role do not,
    and now get `403` (JSON-RPC `-32002`) unless the scope is granted
    explicitly. See [MCP › Capability
    gate](mcp.md#capability-gate).

### Enforcing scopes

Use the manager at any choke point — a route handler, a tool gate, a service
call — independent of HTTP routing:

```python
from baselith.core.auth.manager import get_auth_manager
from baselith.core.auth.types import AuthUser

auth = get_auth_manager()

# Imperative check (raises InsufficientScopeError → HTTP 403):
auth.enforce_scopes(user, "webhooks:write")

# Decorator form (identity passed as `user`/`current_user` kwarg):
@auth.require_scopes("webhooks:write")
async def create_webhook(user: AuthUser):
    ...

# On the identity directly:
if user.has_scope("tenants:manage"):
    ...
```

A denied check raises `InsufficientScopeError` (a subclass of
`InsufficientPermissionsError`), which the API error envelope renders as a
`403` with code `insufficient_scope`.

### Scoped API keys

Mint a least-privilege key with `API_KEYS_SCOPED` — `key=scope|scope` entries,
comma-separated:

```bash
API_KEYS_SCOPED="sk_hook=webhooks:write,sk_ro=chat:read|metrics:read"
```

`sk_hook` can publish webhooks and do nothing else; `sk_ro` is read-only. Each
scoped key is loaded with the `service` role but **no** role-derived data-plane
access beyond its explicit scopes. Programmatically:

```python
auth.api_keys.register_key(
    api_key="sk-test-123",
    user_id="hook-bot",
    scopes={"webhooks:write"},
)
```

### Scoped tokens

`create_token` accepts a `scopes` set that is embedded as a `scopes` JWT claim
and restored on `verify_token`:

```python
token = await auth.create_token(
    "u1", roles={AuthRole.GUEST}, scopes={"webhooks:write"}
)
```

---

## OAuth 2.1 authorization-server primitives

`baselith.core.auth.oidc` is the *relying party* side: it verifies tokens minted by
someone else. `baselith.core.auth.oauth` is the opposite direction — the primitives for
**issuing** tokens others verify. It is pure protocol: no database, no HTTP
framework, no user interface, and no dependency outside the standard library,
`cryptography` and PyJWT. Everything stateful — a client registry, authorization
code storage, signing-key persistence, routes — is deliberately left to the
consumer, which is what lets the same rules serve any storage or transport.

```python
from baselith.core.auth.oauth import (
    ClientType, GrantType, OAuthClient, AuthorizationRequest,
    validate_authorization_request, validate_redirect_uri, resolve_scope,
    assert_grant_allowed, verify_code_challenge, derive_code_challenge,
    build_metadata_document, build_jwks_document,
)
```

### Scope is an intersection, never a union

The rule the whole model rests on: a client can only ever **narrow** what the
subject already holds. `resolve_scope` intersects three sets — what was
requested, what the client is registered for, and what the subject actually has
— and the result can never exceed any of them.

```python
granted = resolve_scope(
    requested=frozenset({"chat:read", "chat:write"}),
    client_allowed=client.allowed_scopes,
    subject_scopes=effective_scopes(user.roles, user.scopes),
    allow_empty=False,   # refuse rather than issue a zero-privilege token
)
```

An empty `requested` means "everything the client and subject share". The
subject side is wildcard-aware through `scope_satisfied`, so an identity holding
`*` or `chat:*` resolves to the concrete scopes those imply — a plain set
intersection would silently lock every privileged identity out. The client side
is **not** expanded: a client's registration is an explicit list by design.

Note the contrast with [Capability Scopes](#capability-scopes-fine-grained-authorization),
where role-derived and explicit grants are a *union*. That is correct there —
those describe what an identity has. Delegation describes what someone else may
use on its behalf, and there the only safe direction is narrowing.

### PKCE is mandatory and S256-only

`verify_code_challenge` refuses any method other than `S256`, including `plain`,
which OAuth 2.1 removes. The comparison is constant-time.

```python
challenge = derive_code_challenge(verifier)          # base64url(SHA-256), unpadded
verify_code_challenge(verifier, challenge, "S256")   # -> bool
```

### Redirect URIs match exactly

`validate_redirect_uri` compares the whole string. No prefix matching, no
wildcards, no path-suffix tolerance — those are how open redirectors turn into
token exfiltration. The single exemption is loopback redirection for native
clients (RFC 8252): `http://127.0.0.1:<any port>` and `http://[::1]:<any port>`
match on scheme, host, path, path parameters and query while ignoring the
port, because a CLI cannot reserve one in advance. The exemption never applies
to a non-loopback host.

Before any comparison the URI must read one way only. A browser and a URL
parser do not always agree on where a host ends
(`http://evil.example\@127.0.0.1/cb` is a loopback address to one and
`evil.example` to the other), so a URI is refused with `invalid_request` when
there is anything in it to disagree about: a backslash, whitespace or a control
character, user information, a fragment, a port that is not a number, no
scheme, or a form the parser does not give back unchanged (an upper-case
scheme, for one).

### Discovery documents

`build_metadata_document` renders RFC 8414 authorization-server metadata and
`build_jwks_document` converts `{kid: PEM}` public keys into a JWKS. The JWKS
builder refuses to emit a key carrying private members (`d`, `p`, `q`, `dp`,
`dq`, `qi`), so passing a private key by mistake raises instead of publishing
it.

The metadata document advertises only what OAuth 2.1 permits: `code` as the sole
response type, `S256` as the sole PKCE method, and no implicit or password
grant.

### Errors

Every failure is a typed exception carrying its RFC 6749 §5.2 code and the HTTP
status it maps to, so the wire format lives in one place rather than being
re-derived at each call site.

| Exception | `error` | Status |
| --------- | ------- | ------ |
| `InvalidRequestError` | `invalid_request` | 400 |
| `InvalidClientError` | `invalid_client` | 401 |
| `InvalidGrantError` | `invalid_grant` | 400 |
| `UnauthorizedClientError` | `unauthorized_client` | 400 |
| `UnsupportedGrantTypeError` | `unsupported_grant_type` | 400 |
| `InvalidScopeError` | `invalid_scope` | 400 |
| `InvalidTargetError` | `invalid_target` | 400 |
| `AccessDeniedError` | `access_denied` | 403 |
| `ServerError` | `server_error` | 500 |

`OAuthError.to_dict()` renders the response body, omitting
`error_description` when empty.

### Token exchange (RFC 8693) — delegation, not impersonation

`GrantType.TOKEN_EXCHANGE` (`urn:ietf:params:oauth:grant-type:token-exchange`)
adds a fourth shape to the model above: a party already holding a token gets a
*narrower* one that still names the original subject, plus a record of who is
now acting for them. Still pure protocol — verifying the presented token,
looking up a client registry and minting the new token are all left to the
consumer; this module only decides whether the exchange is allowed and how
narrow the result must be.

```python
from baselith.core.auth.oauth import (
    SubjectTokenContext, TokenExchangeRequest,
    validate_exchange_request, validate_delegation, resolve_exchange_scope,
    build_actor_claim, build_may_act_claim,
)

validate_exchange_request(actor, request)          # actor must be confidential,
                                                     # registered for the grant,
                                                     # and request.scope non-empty
validate_delegation(                                # rules 5-8: one hop, a real
    subject, actor=actor,                           # user subject, actor in the
    subject_client_actors=issuing_client.allowed_actors,  # allowlist, tenant match
)
granted = resolve_exchange_scope(                   # rule 9: requested ∩
    requested=request.scope,                        # subject.scope ∩
    subject_scope=subject.scope,                     # actor.allowed_scopes
    actor_allowed=actor.allowed_scopes,
)
act = build_actor_claim(actor.client_id)             # {"sub": ..., "client_id": ...}
```

Three properties carry the security weight:

- **One hop only.** `validate_delegation` refuses a subject token that already
  carries an `act` claim — there is no chain to serialize and no depth to
  bound. A consumer that also mints `act` for some other purpose (an
  impersonation feature, say) gets this refusal for free, *provided such a
  token reaches this function at all*: `validate_delegation` runs on an
  already-verified subject token, so a consumer whose impersonation tokens are
  session tokens signed by a different key ring never gets here — they are
  refused earlier, as unverifiable, which is a stronger refusal rather than a
  weaker one. This rule is what stops a token the server itself already
  delegated from being delegated again.
- **Scope only narrows.** `resolve_exchange_scope` intersects three sets —
  requested, what the subject token holds, and what the actor is registered
  for — and raises `InvalidScopeError` rather than return an empty grant, so a
  caller can never mistake "nothing was authorized" for a valid,
  zero-privilege token.
- **The actor is the authenticated client, not a second token.** There is no
  `actor_token` parameter in this model; whatever client authenticated the
  request *is* the actor, so there is exactly one source of truth for who is
  acting.

`TokenExchangeRequest` holds the presented `subject_token`, which is a live
credential until it expires, so the field is excluded from the dataclass
`repr`: a logged or captured request prints its other fields and omits the
token.

The narrowing survives **enforcement**, not just issuance: an agent-delegated
identity (`act` carrying a `client_id`) is adjudicated by its explicit scopes
alone — `AuthUser.effective_scopes()` skips role expansion for it, and the
coarse role gate treats it like a `SCOPED` key (admitted on data-tier routes,
refused by `require_admin`). Without this, a delegated token still carrying
`roles:["admin"]` would union role-derived scopes back in and re-widen to
`"*"`. Admin impersonation (`act` with only `sub`, no `client_id`) keeps the
opposite semantics on purpose: the admin must see exactly what the target
sees. `act` and `may_act` are **reserved claims** — stripped from
`extra_claims`; legitimate minting passes the first-class
`create_token(act=...)` parameter.

**Rule 10 — the target.** `resolve_exchange_target(request=..., actor=...,
subject=...)` validates the RFC 8693 `resource` parameter and returns the
audience the delegated token must carry: no `resource` inherits the subject
token's `aud` unchanged; a requested `resource` must be an RFC 8707 resource
indicator (absolute `http(s)` URI, host present, no fragment) **and** appear
in the actor's registered `OAuthClient.allowed_resources` — a client
registered for no targets gets every `resource` request refused
(`InvalidTargetError`, fail-closed). Audience restriction is what stops a
delegated token being replayed at a different resource server.

`build_may_act_claim(allowed_actors)` returns `{"client_id": sorted(...)}`
when the set is non-empty, `None` otherwise — the consumer attaches it to
tokens issued to a subject with a non-empty actor allowlist. RFC 8693 §4.4
defines `may_act` as identifying *a* party permitted to act on the token; a
list keyed by `client_id` is this module's extension of that shape, since more
than one party may be allowed to act for the same subject. It is advisory —
an offline verifier can see the constraint without a lookup — never the
enforcement point: a consumer must still re-check the allowlist at exchange
time, the way `validate_delegation` above does, so revoking an actor takes
effect immediately rather than only once outstanding tokens expire.

`OAuthClient.allowed_actors` (a `frozenset[str]` of client ids, empty by
default) is the field a consumer's client registry persists to drive
`validate_delegation` and `build_may_act_claim`; this module does not store it
itself.

## The agent principal

A request that carries a delegated token knows who acts (the user, as `sub`), through
which client (`act.client_id`) and with which scopes (the exchange narrowed them). The
places where work happens *without* the request (a queued job, a resumed run, a tool
call made deep in an agent loop, a call from a peer agent) used to know the tenant and,
by an ambient variable, the user, and nothing about the client or about what it was
granted.

`baselith.core.auth.AgentPrincipal` is the narrow, serialisable projection of that
identity that travels to those places. It is **evidence and a cap, not a credential**: it
holds identifiers and the names of the granted scopes, never a token, and it is built
only from something that authenticated (a verified token, a verified A2A peer, a job
whose enqueuer was itself under one), never from a header a client chose.

| Field | Meaning |
|-------|---------|
| `user_id`, `tenant_id` | Who the work is for, and the tenant that owns the data. |
| `client_id` | The authenticated client the agent acts through: a delegation's `act`, or a verified A2A peer. `None` for a user acting as themselves. |
| `scopes` | The concrete scopes a delegation was granted. `None` means *not a delegation, not narrowed*; an empty set is a delegation that holds nothing. |
| `agent_id` | The in-process agent doing the work, when the code that builds the principal knows it. Never read from a token. |
| `credential_id` | The token's `jti`, so an audit row can be tied to it. |
| `person` | Whether the credential was one human being's, used in person (`AuthUser.is_person`). `False` when unknown. |

A `user_id` is not always a person: that of an API key stands for everybody who uses the
key. Code that keeps something about one human being checks `AuthUser.is_person`, or
`person` on the principal where there is no request. It is `False` for an anonymous
caller, an API key (the validator marks its identities with `auth_method: api_key`), the
`service`, `job` and `scoped` roles, a client-credentials token, and anybody acting for
the user: a delegated agent or an impersonating administrator. A client-credentials token
is recognised by `sub` equal to `client_id`, `azp`, `appid`, `cid` or `oid`, or by the
provider's own mark (`gty`, `idtyp: app`, a `service-account-` user name). Give the `service` role to
the machine clients of a provider that does neither.

```python
from baselith.core.auth import current_principal, principal_from_user

principal_from_user(user)          # a delegation: client_id + scopes; a session: neither
principal = current_principal()    # the one the current task runs under, or None
principal.delegated                # True only when scopes is not None
principal.to_dict()                # JSON-safe, sorted scopes; AgentPrincipal.from_dict reads it back
```

`from_dict` reads a stored record **fail-closed**: only a record that says it is not a
delegation (no `scopes`, or `None`) is read as one that is not narrowed. A record that is
not a mapping, or whose `scopes` are not a list, is a delegation that was granted nothing,
so a stored cap that has gone unreadable never turns into full authority. An identifier of
the wrong type is dropped, never guessed, and every field is bounded. A record written
before `person` existed is read as not a person.
An admin impersonation also carries an `act`, without a `client_id`, and is not a
delegation: the administrator sees what the target sees.

**Where it is bound and where it is read.**

| Where | What happens |
|-------|--------------|
| `TenantMiddleware` (every authenticated HTTP request), `enforce_auth`, the MCP gate and a plugin's own request guard | Bind the principal of the verified identity for the work the request starts; the middleware releases it with the tenant and the user, so the cap does not depend on which guard a route uses. |
| `TaskScheduler.enqueue*`, `TenantAwareWorker` and the dead-letter queue | Carry it in the job's metadata, bind it around `perform_job`, and keep it on a dead-lettered job so a replay runs under it again ([Task queue](task-queue.md#who-a-job-runs-as)). |
| Durable runs | Record it with the checkpoint and bind it again on resume ([Orchestration](orchestration.md#resumed-identity)). |
| A2A dispatch | A verified `X-A2A-Peer` becomes the `client_id` ([A2A](a2a.md#per-peer-identity-x-a2a-peer)). |
| The tool chokepoint | The audit record, the hook event and the approval request name the user and the client ([Audit trail](audit-trail.md#tool-invocations-toolinvoke--toolblocked)). |
| A plugin's own permission checks | Read it to narrow a delegation (below). |

**What it changes, and what it deliberately does not.** The core adds evidence
everywhere and takes no authorization decision on the principal itself. A consumer that
decides by user id alone (a permission lookup keyed by `user_id`, an `is_admin(user_id)`
predicate) reads the owner's authority for a delegated agent. It can read
`current_principal()` and, when `principal.delegated` is true and `principal.user_id` is
the user it is asked about, narrow its answer to `principal.scopes`, with an explicit `*` or
`admin` scope keeping the owner's authority. Asking about *another* user (an administrator
acted upon, the target of a grant) is not a question about the caller. The guards that check
scopes explicitly (`enforce_scopes`, the core role gate) already treat a delegation as the
scoped identity it is.

The cap is ambient, and ambient state is lost where the context is not copied (a bare
thread, `run_in_executor`): treat it as a backstop behind the guards that check scopes
explicitly, not as a replacement for them.

Not done here, on purpose: a per-tool `required_scope` enforced at the tool chokepoint,
a rate-limit dimension keyed by client, and granting scopes to a peer. Each is a decision
about what to refuse, taken in its own release; the principal is the input they will read.

## Federated SSO (OpenID Connect)

BaselithCore can accept bearer tokens minted by an external identity provider —
Okta, Auth0, Azure AD, Keycloak, or any OIDC-compliant IdP — alongside its own
HS256 tokens. This is the enterprise SSO path: users log in at the IdP, and the
IdP's access/ID token is presented to the API.

The feature is **opt-in** (`OIDC_ENABLED`) and **additive**. When enabled, the
bearer path verifies a token locally first (self-issued HS256) and only falls
back to OIDC if that fails — so existing self-issued tokens keep working with
zero network dependency.

```mermaid
graph LR
    Client -->|Bearer IdP token| Manager[AuthManager]
    Manager -->|1. local HS256| JWT[JWTHandler]
    Manager -->|2. fallback| OIDC[OIDCVerifier]
    OIDC -->|JWKS discovery + RS256 verify| IdP[(OIDC Provider)]
```

### How verification works

1. The IdP's JWKS endpoint is resolved — either the explicit `OIDC_JWKS_URL`, or
   discovered from `{OIDC_ISSUER}/.well-known/openid-configuration`. The
   discovery document's own `issuer` must equal `OIDC_ISSUER` exactly (OIDC
   Discovery §4.3), and the `jwks_uri` it names is held to the same rules as a
   configured URL (below).
2. The signing key for the token's `kid` is looked up in the cached JWKS
   (fetched through the SSRF-pinned path; the lookup runs in a worker thread so
   the event loop never blocks). The cache is **stale-while-revalidate**: once
   the set is older than `OIDC_JWKS_MAX_AGE_SECONDS` (default 3600, min 60)
   every request keeps verifying against it while **one** background thread
   fetches the replacement. A slow or unreachable provider therefore never
   stalls a request and never holds a worker thread for its latency; a key the
   provider withdrew is honoured from the request after the refresh lands (it
   used to keep verifying until the process restarted). A failed refresh is
   logged at ERROR (`oidc_jwks_refresh_failed_serving_stale`) and retried after
   5 s, and the last known set keeps serving (an IdP outage must not sign
   everyone out) up to a **hard ceiling** of 24 h after the last good fetch
   (twice `OIDC_JWKS_MAX_AGE_SECONDS` if that is longer). Past it, with the
   provider still unreachable, tokens are refused (fail closed,
   `oidc_jwks_past_ceiling_refusing` at ERROR).
   Callers wait only where they must, and then for **one** fetch shared by all of
   them, for at most 15 s: the very first fetch, a set past the ceiling, and an
   unknown `kid` (a key rotation), which forces a re-fetch at most once per
   60 s — the `kid` comes from an unverified header, so without that limit every
   forged token would cost one outbound call to the IdP.
3. The signature (`RS256`/`ES256`), `iss`, `aud`, and `exp` are validated.
4. A token that identifies itself as an **ID token** is refused (below).
5. The local deny-list is consulted (below): the token's deny entry and the
   user's revoked-before stamp are read in **one** round trip.
6. Claims are mapped to an `AuthUser` (see below).

A token that verified is remembered for at most `AUTH_REVOCATION_CACHE_SECONDS`
(never past its `exp`, never after a failure, evicted at once by a revocation on
this worker; see [Revocation staleness bound](#revocation-staleness-bound)), so a
client that repeats one token pays steps 2 to 5 once per window.

A bearer is only tried against the local verifier when its own (unverified)
header allows it: a token whose `alg` is not the one this deployment signs with,
or whose `kid` the configured key ring does not hold, cannot verify locally and
goes straight to the provider. That saves the doomed local check and its
`jwt_verification_failed` warning per federated request; the provider's
signature check still decides, nothing is accepted on the strength of a header.
The per-request "OIDC Authentication successful" line is logged at `DEBUG`.

### Transport rules

- `OIDC_ISSUER`, `OIDC_JWKS_URL` and the discovered `jwks_uri` must be
  **`https`**. Over plain `http` anyone on the path can substitute their own keys
  and mint any identity. The one exemption is a **loopback** host (`localhost`,
  `127.0.0.0/8`, `::1`) for a provider on the developer's own machine; there is no
  setting to widen it. A configured URL that fails the rule leaves OIDC
  **unconfigured** (`is_configured` is `False`, an ERROR names the variable), so
  tokens fall through to local verification only; local auth is unaffected.
- Discovery and JWKS bodies are read with a **1 MiB cap on the decoded size**,
  enforced while the body is inflated (the synchronous twin of
  [`bounded_body`](security.md#bounded-bodies): `identity`, `gzip` and `deflate`
  only, `Accept-Encoding: gzip, deflate` is sent, anything else is refused before it
  is read), so a provider (or anything in front of it) cannot stream, or
  compress, its way past the cap through a request a forged `kid` can trigger.

### Revoking a federated token

The IdP owns these tokens, but "sign out everywhere", an account disable or a
leaked access token must take effect here without waiting for `exp`. The verifier
keeps a local deny-list on the same storage the local JWT blacklist uses:

```python
await auth.oidc.revoke_token(token)        # this token, until its own exp
await auth.revoke_user_tokens(user_id)     # every token issued up to now
await auth.oidc.revoke_user(user_id)       # same stamp, without a local epoch bump
```

- **Per token**: the entry is keyed on the issuer and an identifier of that token
  which the holder cannot change without invalidating the signature: its `jti`,
  else its `uti` (what Entra access tokens carry instead), else a digest of the
  signed header and payload. It is never derived from the signature segment or the
  token string: the holder can rewrite those (non-canonical base64url trailing
  bits, `=` padding, ECDSA's `(r, n-s)` twin signature) and the token still
  verifies, which would let a revoked token back in with one edited character. The
  entry lives until `exp`. `revoke_token` verifies the token first, so it cannot be
  used to blacklist someone else's `jti`.
- **Per user**: a federated token carries no epoch of ours, so it is judged by
  *time*: a token whose `iat` is at or before the user's last invalidation (or that
  has no `iat`) is refused. That timestamp is the very key `revoke_user_tokens`
  writes, so one call ends local and federated sessions of that identity. It is
  keyed on the identity claim's value; one verifier trusts one issuer, so the
  issuer would add nothing to the key.
- **Storage**: Redis when `CACHE_BACKEND=redis` (shared by every worker, survives a
  restart); otherwise a process-local store, and production logs
  `oidc_revocation_store_per_process`. With the process-local store a revocation is
  not seen by other workers and `revoke_user_tokens` (which writes to Redis) does
  not reach it: set `CACHE_BACKEND=redis` for federated revocation to be effective.
- **Fail mode**: an unreachable Redis refuses the token (as the local blacklist
  does), and `revoke_token`/`revoke_user` return `False` so the caller does not
  report a revocation that was not recorded.

!!! note "`AuthManager.revoke_token` and OIDC"
    `AuthManager.revoke_token` still forwards only to the local JWT handler. For a
    federated token call `auth.oidc.revoke_token(token)` as well.

### ID tokens are not bearer credentials

An ID token is addressed to the *client* to prove who signed in; it is not a
credential for an API. A token is refused (generic `Invalid OIDC token`, logged as
`oidc_id_token_refused` with the marker) when it says so itself: it carries
`at_hash` or `c_hash` (defined only for ID tokens), its `typ` header is an
`id_token` value, or its `typ` claim is `ID` (Keycloak's label). Only unambiguous
markers count, because providers disagree on `typ`: a token with no `typ`, with
`JWT`, or with `at+jwt` (RFC 9068) is accepted as before. There is no switch: send
the access token.

### Claim mapping

| Setting               | Default   | Maps to                                  |
| --------------------- | --------- | ---------------------------------------- |
| `OIDC_USERNAME_CLAIM` | `sub`     | `AuthUser.user_id`                       |
| `OIDC_ROLES_CLAIM`    | `roles`   | roles (translated via `OIDC_ROLE_MAP`)   |
| `OIDC_SCOPES_CLAIM`   | `scope`   | capability scopes (space-string or array)|
| `OIDC_TENANT_CLAIM`   | *(none)*  | `AuthUser.tenant_id`                      |

With `OIDC_TENANT_CLAIM` **unset** every federated identity is in the `default`
tenant (a single-tenant deployment). With it **set**, a token that does not carry
the claim — or carries something that is not a plain string or number — is
**refused** with the generic `Invalid OIDC token` (the log line
`oidc_tenant_claim_missing` names the claim). Before, it fell back to `default`,
which is the operator's own tenant: an identity the provider never placed in a
tenant landed beside the deployment's own data.

IdP group/role strings are translated to BaselithCore [roles](#role-based-access-control-rbac)
via `OIDC_ROLE_MAP`; unmapped identities receive `OIDC_DEFAULT_ROLE` (`user`).
The resulting roles drive the same [capability scopes](#capability-scopes-fine-grained-authorization)
as any other identity.

### Example (Keycloak)

```bash
OIDC_ENABLED=true
OIDC_ISSUER=https://keycloak.example.com/realms/prod
OIDC_AUDIENCE=baselith-api
OIDC_ROLES_CLAIM=realm_access.roles   # provider-specific claim path
OIDC_ROLE_MAP="baselith-admins:admin,baselith-users:user"
OIDC_TENANT_CLAIM=org_id
```

!!! note "JWKS path varies by provider"
    Okta, Azure AD and Keycloak each expose JWKS at a different path, so the
    discovery document is read by default. Set `OIDC_JWKS_URL` explicitly to skip
    discovery (one fewer round-trip) or for providers with a non-standard layout.

---

### API Key Hashing

To prevent sensitive API keys from leaking into distributed logs or the Redis cache, BaselithCore **hashes all API keys** using SHA-256 before using them as identifiers for rate limiting.

When a request is received with `x-api-key`:

1. The key is validated against the database.
2. If valid, its SHA-256 hash is computed.
3. The hash is used as the key in Redis for tracking request counts.

This ensures that even if a Redis instance is compromised, the original API keys cannot be recovered from the rate-limiting keys.

---

## Admin Lockout

Failed admin login attempts are tracked in Redis. After **5 consecutive failures** within a 60-second window, the account is locked for **15 minutes**. A successful login clears the counter.

This protects against brute-force attacks on the `/admin` interface without requiring an external WAF.

The lock is per source address, so a guesser with many addresses gets a fresh budget from each. Failed verifications from every source are therefore also charged to one **global ceiling** (50 in a minute, derived from the per-source threshold); while it is tripped, a source that has not signed in as admin within the last 12 hours gets the same `429` before its credential is compared. See [Admin Account Lockout](../advanced/security.md#admin-account-lockout) for what it protects and what it does not. In production a plaintext `ADMIN_PASS` shorter than 16 characters is refused at startup unless `ADMIN_PASS_HASHED` is set.

A lockout check reads the source's counter and the global-ceiling flag together (one `MGET`); the up-front check is not repeated for a request that has just made it, while the check inside the KDF slot, which guards a burst, always runs; and a success does not delete a counter it has just read as absent. A steady admin Basic request (the `/metrics` scrape) costs two Redis round trips instead of seven.

!!! info "Redis-down fallback"
    If Redis is temporarily unavailable, admin lockout state falls back to an **in-memory counter** within the current process. This ensures brute-force protection is maintained even during Redis outages, though the in-memory state is not shared across multiple worker processes.

---

## Multi-Factor Authentication (TOTP)

A second authentication factor (TOTP / RFC 6238) plus single-use recovery codes is available via `AuthManager.mfa`, satisfying **NIS2 Art. 21(2)(j)**. It is **opt-in** (`MFA_ENABLED`, default off), dependency-free, and compatible with standard authenticator apps. Enabling it does not change the JWT / API-key / OIDC paths — it is a login step-up your application invokes.

```python
auth = get_auth_manager()
enrollment = auth.mfa.enroll("alice@example.com")   # secret + recovery codes
...
auth.mfa.verify_code(secret, submitted_code)        # ±30s skew tolerance
```

From async code call `await auth.mfa.averify_code(...)`: the guard's Redis calls are synchronous, and the async twin runs them in a worker thread instead of on the event loop. The same applies to the replay guards (`RedisClaimLedger.aclaim`, the AP2 `RedisReplayGuard.aregister_once`, the A2A `averify_signature`): same atomic `SET NX EX`, same degrade/fail-closed behaviour, off the loop.

Full enrollment/verification flow, configuration, and operational guidance: **[Multi-Factor Authentication (TOTP)](mfa.md)**.

---

## Audit Logging

Every authentication event produced by `enforce_auth` emits a structured log line:

| Level     | Event              | Fields included               |
| --------- | ------------------ | ----------------------------- |
| `DEBUG`   | Successful auth      | `user`, `role`, `ip`, `path`          |
| `WARNING` | Unauthorized (401)   | `ip`, `user-agent`, `path`            |
| `WARNING` | Rejected credential  | `error`, `reason`, `ip`, `path`       |
| `WARNING` | Forbidden (403)      | `user`, `roles`, `ip`, `path`         |

Log format example:

```text
AUDIT | AUTH | ok      | user=u-123 role=user ip=10.0.0.5 path=/chat
AUDIT | AUTH | unauthorized | ip=1.2.3.4 ua=curl/7.x path=/admin
AUDIT | AUTH | unauthorized | error=InvalidTokenError reason=Invalid token ip=1.2.3.4 path=/chat
AUDIT | AUTH | forbidden    | user=u-123 roles=['user'] ip=10.0.0.5 path=/admin
```

The audit trail's logger sink writes each event as **structured fields** (`event_id`, `event_type`, `user_id`, `tenant_id`, `session_id`, `resource`, `action`, `details`, `success`, `ip_address`, plus `event_timestamp` for the event's own instant; the log entry keeps its own `timestamp`), under the message `audit_event`. It used to write one pre-rendered JSON document as the message. A field holding nothing (`None` or `""`) is left as it is by the redaction pass rather than rewritten to `[REDACTED]`.

The `user-agent` field is truncated to 200 characters to prevent log injection via oversized headers, and the `reason` field goes through `baselith.core.utils.logsafe.sanitize_log_value` for the same reason (it can carry caller-controlled text, such as an unrecognised `kid`).

---

## Error disclosure: the 401 body says nothing

A rejected credential always yields the **same** response body:

```json
{ "status": 401, "detail": "Authentication required.", "code": "unauthorized", ... }
```

Both 401 paths in `enforce_auth` — a credential that raised an `AuthError`, and one that merely resolved to anonymous — return that identical string. Nothing about *which* check failed reaches the client, because that would be an oracle: PyJWT's own text names the failing step ("Signature verification failed", "Audience doesn't match", "Token is missing the \"exp\" claim"), telling whoever is probing exactly what to fix on the next attempt, one field at a time.

`JWTHandler.verify_token` therefore raises `InvalidTokenError("Invalid token")` for **every** non-expiry failure (and `OIDCVerifier.verify` raises `InvalidTokenError("Invalid OIDC token")`). The diagnostic is not lost — it goes two places instead:

- a `jwt_verification_failed` / `oidc_verification_failed` WARNING carrying `reason` (the PyJWT exception class) and `detail` (its sanitized message), emitted at the point of failure so it is recorded regardless of which caller invoked verification;
- the exception's `__cause__`, which keeps the original PyJWT exception — this is what `AuthManager` reports on its `JWT Authentication failed` audit line.

An **expired** token is the deliberate exception: it still raises `TokenExpiredError("Token has expired")`, a fixed string of our own (never PyJWT's), because a client needs to distinguish "refresh and retry" from "re-authenticate".

!!! warning "Don't reintroduce the leak"
    Any new code that turns an auth exception into an HTTP response must send a fixed message, not `str(exc)`. Route-level handlers get this for free through the RFC 9457 envelope in `baselith/core/api/errors.py`.

---

## Tenant Context Propagation

When a protected endpoint is called, `enforce_auth` writes the authenticated `AuthUser` to `request.state.user` **and** overrides the tenant context via `set_tenant_context(user.tenant_id)`. This ensures that `get_current_tenant_id()` returns the correct tenant for the duration of the request, even though `TenantMiddleware` runs before the FastAPI dependency graph is evaluated.

```python
# In any service called from a protected endpoint:
from baselith.core.context import get_current_tenant_id

tenant = get_current_tenant_id()  # Always correct — set by enforce_auth
```

### The platform tenant

Roles say what a credential may do, not where. The tenant on the principal
decides whether it may reach the surfaces that act on the **whole deployment**
(plugin management and updates, the Backstage export, indexing, `GET /status`, the
compliance registers, the retention sweep): only a credential bound to the
platform tenant may, whatever its role. The predicate is
`baselith.core.auth.platform.is_platform_user(user)`
(`user.tenant_id == platform_tenant_id()`), the tenant is `PLATFORM_TENANT_ID`
(`default` unless set), and the route-side gate is
`baselith.core.middleware.platform_guard`. API keys and tokens without a tenant
claim carry `default`, so a multi-tenant deployment sets a dedicated id. See
[Platform tenant](../advanced/security.md#platform-tenant).

### Reserved tenant ids cannot be minted

`baselith.core.context.RESERVED_TENANT_IDS` (currently `{"system"}`) names identities the
framework binds for its own maintenance work — see
[`system_tenant_scope()`](db.md#row-level-security-session-binding) and
[Multi-Tenancy › Row-Level Security](../advanced/multi-tenancy.md#defense-in-depth-row-level-security).
Migration `010_system_tenant_rls_exemption` grants the `system` tenant
visibility of **every** tenant's rows, so a token that asserted it would be a
total-access credential.

Both `JWTHandler.create_token` and `create_refresh_token` (`baselith.core.auth._jwt_issue`)
check `tenant_id` against this set before embedding it and raise
`baselith.core.context.ReservedTenantError` (a `ValueError` subclass) if it matches —
refusing the claim at issuance, rather than relying on every verifier to reject
it later. The request boundary applies the same refusal on the way in:
`enforce_auth` (`baselith/core/middleware/security.py`) and `TenantMiddleware`
(`baselith/core/middleware/tenant.py`) bind a principal's tenant via
`baselith.core.context.bind_principal_tenant`, which raises the same
`ReservedTenantError` rather than let a token or API key that names `system`
be bound to the request context.

---

## Configuration

Settings are managed via `SecurityConfig` in `baselith/core/config/security.py`.

| Variable               | Default | Description                                                  |
| ---------------------- | ------- | ------------------------------------------------------------ |
| `SECRET_KEY`           | -       | **Mandatory** key for signing tokens (min 32 chars)          |
| `JWT_ALGORITHM`        | `HS256` | Algorithm used for JWT signing                               |
| `JWT_KEYS`             | -       | Verification key ring `kid=key,...` — see [Key rotation](#key-rotation-without-logging-everyone-out) |
| `JWT_ACTIVE_KID`       | -       | Ring entry that signs new tokens (required with more than one key) |
| `JWT_SIGNING_KEY`      | -       | Private key for asymmetric signing; omit on verify-only services |
| `JWT_ISSUER`           | `APP_BASE_URL` | `iss` claim added to tokens and validated on decode |
| `JWT_AUDIENCE`         | `APP_BASE_URL` | `aud` claim added to tokens and validated on decode |
| `JWT_STRICT_VALIDATION`| auto    | Rejects tokens missing `aud`/`iss`. Enabled automatically when `AUTH_REQUIRED=true` and both resolve |
| `AUTH_ACCESS_TOKEN_LIFETIME` | `3600` | Access-token lifetime in **seconds** (min 60). Legacy alias `AUTH_SESSION_LIFETIME` is accepted for the same field |
| `API_KEYS_SCOPED`      | -       | Least-privilege scoped keys: `key=scope\|scope,...` (see [Capability Scopes](#capability-scopes-fine-grained-authorization)) |
| `API_KEY_REVOCATION_FAIL_MODE` | `closed` | `closed`/`open` — what an unreadable API-key denylist means, see [API key revocation on a denylist outage](#api-key-revocation-on-a-denylist-outage) |
| `OIDC_ENABLED`         | `false` | Enable federated SSO via an external OIDC provider           |
| `OIDC_ISSUER`          | `None`  | OIDC issuer URL (validated as `iss`)                         |
| `OIDC_AUDIENCE`        | `None`  | Expected `aud` for IdP tokens                                |
| `OIDC_JWKS_URL`        | `None`  | Explicit JWKS endpoint (else discovered from the issuer)     |
| `OIDC_ALGORITHMS`      | `RS256` | Accepted signing algorithms (comma-separated)               |
| `OIDC_ROLE_MAP`        | -       | `idp_role:app_role,...` mapping to BaselithCore roles        |
| `OIDC_JWKS_MAX_AGE_SECONDS` | `3600` | Longest the cached OIDC JWKS is trusted before it is re-fetched (min 60), see [How verification works](#how-verification-works) |
| `JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS` | `30` | Longest one login's refresh lineage may be rotated; `0` disables the cap, see [Token Rotation Flow](#token-rotation-flow) |
| `AUTH_REVOCATION_CACHE_SECONDS` | `5` | How long a worker remembers that an API key / JWT / OIDC token was not revoked (`0` disables, max `5`): the staleness bound of a cross-worker revocation, see [Revocation staleness bound](#revocation-staleness-bound) |
| `JWT_ACCEPT_LEGACY_SECRET_KEY` | `true` | With a `JWT_KEYS` ring, keep verifying kid-less tokens against `SECRET_KEY`; `false` retires it, see [Key rotation](#key-rotation-without-logging-everyone-out) |

The last four live in `TokenLifecycleConfig`
(`baselith/core/config/token_lifecycle.py`), not `SecurityConfig`, which sits at the
file-size cap; they bind the same environment the same way.

The refresh-token lifetime of a *single* token has no variable: `AuthManager`
constructs `JWTHandler` without overriding its `refresh_lifetime=604800` (7 days)
default. The lineage cap above is what bounds repeated rotation.

!!! warning "Security"
    Never deploy to production with a `SECRET_KEY` shorter than 32 characters or the default `admin` password. The system will issue a warning at startup if insecure defaults are detected.
