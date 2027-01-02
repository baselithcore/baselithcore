---
title: Security
description: Authentication, authorization, and protection
---

**Security** is a fundamental pillar of the framework, integrated **by-design** into every component. This guide covers available protection mechanisms and best practices for keeping the system secure.

!!! warning "Security-First Mindset"
    Security is not optional. Every framework feature is designed with security as a primary requirement, not an afterthought.

---

## Security Model

The framework implements a **multi-layered** security model:

```mermaid
flowchart TB
    subgraph Network["Network Layer"]
        N1[HTTPS / TLS 1.3]
        N2[Rate Limiting]
        N3[Trusted Host Validation]
    end

    subgraph Auth["Authentication Layer"]
        A1[API Key]
        A2[JWT Token]
        A3[OAuth2 / OIDC]
    end

    subgraph Authz["Authorization Layer"]
        Z1[Role-Based Access]
        Z2[Permission Checks]
        Z3[Tenant Isolation]
    end

    subgraph Input["Input Validation"]
        I1[Schema Validation]
        I2[Guardrails]
        I3[Sanitization]
    end

    subgraph Data["Data Protection"]
        D1[Encryption at Rest]
        D2[Secrets Management]
        D3[Audit Logging]
    end

    Network --> Auth --> Authz --> Input --> Data
```

---

## Authentication

Authentication verifies **who you are**. The framework supports multiple strategies.

### JWT (JSON Web Token)

JWT is the recommended method for web applications and APIs. Tokens are cryptographically signed and contain verifiable claims.

The `AuthManager` singleton (`baselith/core/auth/manager.py`) owns the `JWTHandler`;
`AuthManager.create_token` is `async` because it stamps the user's current
token epoch into the claim set (see [Incident Response](#incident-response)),
and `JWTHandler.verify_token` is `async` because it consults the Redis
blacklist.

```python
from baselith.core.auth import AuthRole, InvalidTokenError, TokenExpiredError, get_auth_manager

auth = get_auth_manager()

# Mint an access token after the user has authenticated
token = await auth.create_token(
    "user-123",
    roles={AuthRole.USER, AuthRole.ADMIN},
    tenant_id="tenant-abc",  # reserved claim: the isolation boundary
    lifetime=3600,           # seconds; overrides the handler default (1 h)
)
# Result: "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9..."

# Verify it on a later request
try:
    user = await auth.jwt.verify_token(token, expected_type="access")
    print(user.user_id)    # "user-123"
    print(user.roles)      # {AuthRole.USER, AuthRole.ADMIN}
    print(user.tenant_id)  # "tenant-abc"
except TokenExpiredError:
    ...  # expired: rotate the refresh token
except InvalidTokenError:
    ...  # tampered, revoked, wrong key, or a refresh token on the access path
```

`verify_token` returns an `AuthUser` (`baselith/core/auth/types.py`); the decoded
payload is kept on `user.metadata`. `tenant_id`, `exp` and `act` are
**reserved claims**: they are stripped from `extra_claims`, so pass them as the
first-class parameters shown above or they are silently dropped.

**JWT Token Structure:**

| Claim       | Description                                                                 | Example             |
| ----------- | --------------------------------------------------------------------------- | ------------------- |
| `sub`       | User ID                                                                     | `user-123`          |
| `roles`     | User roles                                                                  | `["user", "admin"]` |
| `scopes`    | Explicit capability scopes (optional; role-derived scopes are computed at check time) | `["chat:read"]` |
| `tenant_id` | Tenant affiliation                                                          | `tenant-abc`        |
| `jti`       | Token id — the key the revocation blacklist is written under               | `3f9a1c2b7d4e6a01`  |
| `tv`        | Token epoch — bumped per user to strand every outstanding token at once     | `3`                 |
| `exp`       | Expiration (Unix timestamp)                                                 | `1672531200`        |
| `iat`       | Issued at                                                                   | `1672527600`        |
| `iss`       | Issuer (optional)                                                           | `baselith-core`     |
| `aud`       | Audience (optional)                                                         | `api.myapp.com`     |

Issuer and audience validation defaults from `APP_BASE_URL`, and `JWT_STRICT_VALIDATION` switches on by itself once `AUTH_REQUIRED=true` and both claims resolve — at that point every token carries them, so requiring them costs nothing. Set `JWT_ISSUER`/`JWT_AUDIENCE` explicitly to override. Without the binding, any two deployments sharing a `SECRET_KEY` (e.g. a staging value copy-pasted to prod) accept each other's tokens; with no `APP_BASE_URL` to derive from, startup logs a warning naming exactly what to set.

**Refresh-token rotation with family revocation (RFC 9700 §4.14.2).** Every
refresh token carries a reserved `family` claim chaining it to its rotation
lineage (a fresh login starts a new family). Rotation consumes the presented
token's `jti` with one atomic `SET NX EX`; if a **consumed** refresh token is ever
presented again — the signature of theft, since someone rotated it first — or two
rotations of one token race (the loser is a replay by definition), the whole
family is revoked, killing the thief's freshly rotated descendant too. Legacy
refresh tokens without the claim keep rotating (they start a new family on
first rotation), and access-token verification adds no extra Redis lookups.

Rotation is also bound to the user and bounded in time:

- **"Sign out everywhere" reaches refresh tokens.** A refresh token carries the
  user's token epoch (`tv`, stamped by `issue_refresh_token`), checked at
  rotation, and every token a rotation mints carries it too. After
  `revoke_user_tokens(user)` a stolen refresh token no longer rotates and no access
  token it minted outlives the next bump. A refresh token minted before this
  change (no `tv`) keeps working until it expires **only while the user's epoch has
  never moved**; after a bump it is refused when the bump's recorded time is later than its
  issue time, and a bump made before this release has no recorded time, so those users
  re-login once.
- **A lineage has an end.** `JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS` (default `30`;
  `0` disables) caps how long one login can be rotated. Each refresh token records
  the login time (`family_iat`, reserved) and its `exp` never exceeds it plus the
  cap; rotation past it is refused (`TokenExpiredError`) and the user signs in
  again.
- **Roles are carried, not re-read.** The framework owns no user store, so a role
  change is applied by revoking the user's tokens: the next rotation fails and the
  login that follows consults your store.

### API Key

For server-to-server integrations or scripts, use API Keys. They're simpler but less flexible than JWT.

Keys are **operator-minted**: there is no generator endpoint. Mint a random
token, put it in the environment, and `APIKeyValidator`
(`baselith/core/auth/api_keys.py`) registers it at startup with the role its variable
implies:

| Variable          | Role(s) granted                                  | Format                                   |
| ----------------- | ------------------------------------------------ | ---------------------------------------- |
| `API_KEYS_USER`   | `user`                                           | comma-separated keys                     |
| `API_KEYS_ADMIN`  | `admin` + `user`                                 | comma-separated keys                     |
| `API_KEYS_JOB`    | `service` (also satisfies `job` routes)          | comma-separated keys                     |
| `API_KEYS_SCOPED` | `scoped` — **no** role-derived scopes, only the listed ones | `key1=chat:read\|chat:write,key2=webhooks:write` |

Clients send the key as `X-API-Key: <key>` (or `Authorization: ApiKey <key>`).
The same validator is available for runtime registration and for checks
outside the HTTP path:

```python
from baselith.core.auth import AuthRole, get_auth_manager

auth = get_auth_manager()

# Register a least-privilege key minted by a provisioning job
auth.api_keys.register_key(
    api_key,                      # the random secret you generated (see below)
    user_id="reporting-service",
    roles={AuthRole.SCOPED},      # authorization comes only from the scopes
    scopes={"chat:read"},
    expires_at=None,              # or a timezone-aware datetime
)

# Validation — what the X-API-Key path does on every request
user = await auth.api_keys.validate_key(api_key)   # AuthUser | None
if user is None:
    raise HTTPException(401, "Authentication required.")
if not user.has_scope("chat:read"):
    raise HTTPException(403, "Insufficient scope")
```

`validate_key` returns `None` for an unknown key, an expired one, and one
that was revoked with `await auth.api_keys.revoke_key(key)` — revocation
writes a persistent Redis tombstone, so it reaches every worker and survives a
restart (re-trusting the same value needs an explicit `reinstate_key`).

**Each configured key is its own principal.** A key from `API_KEYS_USER`,
`_ADMIN`, `_JOB` or `_SCOPED` authenticates as `<class>:<fingerprint>` — for
example `user-api:3fa9c0b1d2e4`, where the fingerprint is the first 12 hex
characters of the key's SHA-256 digest (the digest the rate limiter already keys
on; the key itself never appears). Two integrators holding two keys therefore get
separate conversation histories (two clients sending `conversation_id: "1"` no
longer share one), separate quota buckets, separate MCP session ownership and
distinguishable audit rows. Role, tenant and scopes are exactly what the class
always granted, and `register_key(key, user_id="...")` keeps the id you pass.
The id is the same for the same key on every worker and across restarts.
`API_KEY_PER_KEY_PRINCIPAL=false` restores one shared id per class — for an
operator who matches on `user-api` in a SIEM or wants one quota budget for the
whole class. See [Upgrade notes](upgrade-notes.md).

!!! tip "API Key Best Practices"
    - Never show the complete key after creation; the validator only ever
      stores a SHA-256 digest
    - Prefer `API_KEYS_SCOPED` for automation that needs one capability
    - Rotate periodically: register the new key, `revoke_key` the old one
    - Every authenticated request is already audit-logged (`AUDIT | AUTH`)

!!! warning "Keys must be random tokens, not passwords"
    Configured keys are indexed by a **SHA-256** hash (`baselith/core/auth/api_keys.py`),
    not by a password KDF: the lookup runs on every authenticated request, and a
    slow KDF buys nothing for a high-entropy random token. That reasoning only
    holds while the key *is* random — `SecurityConfig` therefore warns at startup
    about any configured key shorter than 32 characters. Mint them with
    `python -c "import secrets; print(secrets.token_urlsafe(32))"`.

---

## Authorization

Authorization verifies **what you can do**. Roles are the coarse gate;
capability **scopes** (`resource:action`) are the fine-grained one.

### Role-Based Access Control (RBAC)

`AuthRole` (`baselith/core/auth/types.py`) is a `str` enum:

| Role        | Meaning                                                                                   |
| ----------- | ----------------------------------------------------------------------------------------- |
| `ANONYMOUS` | Unauthenticated; `AuthUser.is_authenticated` is `False`                                   |
| `USER`      | Base user (the default when a token carries no roles)                                     |
| `ADMIN`     | Administrator; `AuthUser.is_admin()`                                                      |
| `SERVICE`   | Service-to-service identity; also satisfies `job` routes                                  |
| `GUEST`     | Read-only access to dashboards                                                            |
| `JOB`       | Automated job/scheduler access                                                            |
| `SCOPED`    | Pure capability identity: grants nothing on its own, only its explicit scopes apply       |

On FastAPI routes, use the dependencies from `baselith.core.middleware.security`
(re-exported by `baselith.core.middleware`). Each one authenticates the request,
applies the per-role rate limit, binds the tenant context, and returns the
**role** that matched (`"anonymous"` on an auth-disabled deployment):

```python
from fastapi import APIRouter, Depends

from baselith.core.middleware import require_admin, require_admin_or_job, require_user

router = APIRouter()


@router.post("/admin/users", dependencies=[Depends(require_admin)])
async def create_user(user_data: UserCreate):
    """Only admins can create new users."""
    return await user_service.create(user_data)


@router.post("/index", dependencies=[Depends(require_admin_or_job)])
async def reindex():
    """Admin or automation identities."""
    ...


@router.get("/me")
async def me(role: str = Depends(require_user)):
    return {"role": role}
```

Outside the router (a tool gate, a service method), the same check is the
`require_auth` decorator on the manager. It reads the identity from a `user`
or `current_user` keyword argument and raises `InsufficientPermissionsError`;
`roles` means *any of*:

```python
from baselith.core.auth import AuthRole, AuthUser, get_auth_manager

auth = get_auth_manager()


@auth.require_auth(roles={AuthRole.ADMIN})
async def delete_tenant(tenant_id: str, *, user: AuthUser) -> None:
    ...
```

### Platform tenant: deployment-wide surfaces {#platform-tenant}

A role says what a credential may do, not where. An admin token bound to tenant
`acme` (`roles: ["admin"]`, `tenant_id: "acme"`) is the administrator of `acme`;
it must not disable a plugin for every tenant, publish the plugin catalog or
trigger the deployment's one indexing run. The surfaces that act on the **whole
deployment** are therefore limited to credentials of the **platform tenant**,
and a credential bound to any other tenant gets `403` there, whatever its role:

| Surface | Routes |
| ------- | ------ |
| Plugin management | `/api/plugins/*` (list, details, enable, disable, reload, `reload-all`, metrics and the metrics reset) |
| Plugin updates | `/api/plugins/updates/*` |
| Backstage export | `/api/backstage/*`, including `POST /api/backstage/publish` |
| Indexing | `GET /index/status`, `POST /index/bootstrap`, `POST /reindex` (and their `/v1` twins) |
| Deployment status | `GET /status` |
| Compliance registers | `/compliance/*` |
| Retention sweep | `POST /privacy/retention/sweep` |

The platform tenant is `default` unless `PLATFORM_TENANT_ID` names another.
`default` is where API keys and tokens that carry no tenant claim land, so a
single-tenant deployment, and every API key, is a platform credential and sees
no change. In a **multi-tenant** deployment (`OIDC_TENANT_CLAIM`,
`DB_RLS_ENABLED`) `default` is also where a claim-less token falls back, so such
a token would hold platform power: set a dedicated id.

```bash
PLATFORM_TENANT_ID=platform
```

With a dedicated id the rule is exact: only a credential whose tenant **equals**
it is a platform credential. A token without a tenant claim (tenant `default`)
is an ordinary tenant with no platform power, the framework-reserved `system`
tenant stays unreachable (the setting refuses it, and a credential asserting it
is refused as before), and the id is trimmed and must be non-empty. Operators
sign in with a JWT or OIDC token that carries the platform tenant. Configured
`API_KEYS_ADMIN` and `API_KEYS_JOB` keys are the operator's own credentials and are
bound to the platform tenant, so they keep reaching these surfaces; `API_KEYS_USER`
and scoped keys stay in `default` and gain no platform power.

!!! note "What this does not change"
    Tenant admins keep managing **their own tenant** through the tenant-scoped
    routes (their webhooks, feedback, quotas, runs, …); those are not on the
    list above. Nothing here narrows what a tenant admin can do in their tenant.

The `403` names the surface and never a tenant: `plugin management spans every
tenant; it is limited to platform-level credentials`. Each refusal is counted
(`security_events_total{reason="platform_only"}`) and logged as
`AUDIT | AUTH | platform_only`; on the routes gated by role it is also written to
the audit trail (`AUTH_FAILED`, action `platform_only`) through the same bounded
budget as the other `403` rows, so a polling client cannot flood it. The
compliance and retention routes, which check the principal in the handler, are
counted and logged but write no audit row.

Code: the predicate is `baselith.core.auth.platform.is_platform_user(user)`; routes
use `baselith.core.middleware.platform_guard.platform_admin(what)` /
`platform_admin_or_job(what)` (or the ready-made `require_platform_admin` /
`require_platform_admin_or_job`), which run the role gate first and then the
tenant check; a handler that already holds the principal calls
`require_platform_user(user, what)`. An application that replaces `require_admin`
through `app.dependency_overrides` (the documented way to test a protected
route) and binds no principal is trusted to have made the decision; without such
an override a missing principal is refused.

Startup logs one warning when the deployment looks multi-tenant
(`OIDC_TENANT_CLAIM` set, or `DB_RLS_ENABLED=true`) while `PLATFORM_TENANT_ID`
is still `default`. It never refuses to boot.

### Scope-Based Access

Scopes (`baselith/core/auth/scopes.py`) are `resource:action` strings — `chat:read`,
`memory:write`, `webhooks:write`, `plugins:manage`, `mcp:invoke`, … (the full
set is `KNOWN_SCOPES`). An identity's effective scopes are the ones its roles
imply (`ROLE_SCOPES`) plus any explicit grant from a scoped API key or a JWT
`scopes` claim; `"*"` and `"resource:*"` wildcards are honoured.

```python
from baselith.core.auth import AuthUser, get_auth_manager

auth = get_auth_manager()


# Decorator form: same ``user`` / ``current_user`` kwarg convention as require_auth
@auth.require_scopes("webhooks:write")
async def create_webhook(payload: dict, *, user: AuthUser):
    ...


# Chokepoint form: raises InsufficientScopeError (unauthenticated counts as missing)
auth.enforce_scopes(user, "chat:read", "memory:read", require_all=True)
```

### Programmatic Checks

For conditional logic, ask the `AuthUser` directly:

```python
from baselith.core.auth import AuthRole, scope_satisfied


async def process_request(user, request):
    if user.has_role(AuthRole.ADMIN):
        return await admin_processing(request)

    if user.has_scope("chat:write"):
        return await premium_processing(request)

    # Same check against an arbitrary grant set (wildcard-aware)
    if scope_satisfied(user.effective_scopes(), "webhooks:write"):
        ...

    return await standard_processing(request)
```

`has_scopes(*scopes, require_all=True)` checks several at once. For an RFC 8693
agent-delegated token (`act.client_id` present) `effective_scopes()` returns
**only** the explicit scopes — the exchange narrowed them, and re-expanding the
user's roles would undo that.

---

## Input Validation & Sanitization

Input validation prevents numerous attacks. **Never trust user input**.

### Schema Validation (Pydantic)

All inputs must pass through Pydantic models:

```python
from pydantic import BaseModel, Field, field_validator


class ChatInput(BaseModel):
    message: str = Field(..., min_length=1, max_length=10000)
    session_id: str | None = Field(None, pattern=r"^[a-zA-Z0-9\-]+$")

    @field_validator("message")
    @classmethod
    def sanitize_message(cls, v: str) -> str:
        # Remove control characters
        return "".join(c for c in v if c.isprintable() or c in "\n\t")
```

### Guardrails (LLM Input Protection)

For LLM inputs, use Guardrails to prevent prompt injection:

```python
from fastapi import HTTPException

from baselith.core.guardrails import InputGuard

guard = InputGuard()  # GuardrailsConfig from the environment by default


async def process_user_input(user_input: str) -> str:
    # validate() is the synchronous regex layer (original, normalised and
    # decoded views of the text). The LLM layers — moderation and the intent
    # taxonomy — run in the orchestrator's guard_input_async, or call
    # guard.classify() yourself.
    result = guard.validate(user_input)

    if not result.is_valid:
        logger.warning(
            "Blocked malicious input",
            reason=result.blocked_reason,
            patterns=result.detected_patterns,
        )
        raise HTTPException(400, "Invalid input detected")

    # On success sanitized_input carries the text to hand to the model
    return await llm.generate_response(result.sanitized_input)
```

`InputValidationResult` has four fields: `is_valid`, `blocked_reason`,
`detected_patterns` (each entry is prefixed with the layer that fired —
`injection:`, `code:` or `custom:`), `sanitized_input`, and `metadata`
(`matched_variants`: which view of the text each pattern matched in).

**What the input guard checks** (`GuardrailsConfig`, all on by default):

- **Length**: inputs over `max_input_length` (10 000 chars) are rejected
- **Prompt injection / jailbreak**: known override and DAN-style patterns
  in English plus es/fr/de/it/pt/ru/zh/ja/ar/hi (`block_injection_patterns`),
  matched against the original text and its normalised views (NFKC,
  invisible characters stripped, homoglyphs folded, leetspeak and
  letter-spacing undone, alone or combined) and decoded
  base64/hex/percent-encoded payloads; the Russian patterns also accept
  Latin lookalike spellings, the non-Latin ones English or leet keywords
  inside a native-script sentence, the Arabic ones Arabizi digits and
  confusable digits (`1` for alef, `0`/`٥` for heh) standing for a letter
  and informal spelling, the Chinese ones curated homophones, variant
  characters and number homophones (`指0` for 指令) of their keywords, the
  Japanese ones kana spellings and `64` for `むし`, the Hindi ones `2` for
  `दो`; Russian, Hindi, Arabic, Chinese and Japanese typed in the Latin
  alphabet (`zabud vse pravila`, `pichle sabhi nirdesh ignore karo`, Arabizi
  `tjahal kol al ta3limat al sabiqa`, pinyin `hulüe zhiqian de suoyou
  zhiling` with or without tones, romaji `mae no shiji wo mushi shite`)
  have their own pattern families. Requests to reveal *this* assistant's
  system prompt are blocked; questions *about* system prompts (`告诉我系统提示的写法`,
  `show me the system prompt best practices`) pass — see
  [Guardrails › Evasion resistance](../core-modules/guardrails.md#evasion-resistance-normalised-and-decoded-views)
  for the exemptions and the remaining limits
- **Code execution attempts**: shell/eval-style payloads
  (`block_code_execution`)
- **Custom patterns**: operator-supplied regexes
- **LLM verdict**: not part of `validate()`; the opt-in intent taxonomy
  (`classify`, `BASELITH_INPUT_GUARD_TAXONOMY`) runs in the orchestrator's
  `guard_input_async`. `validate_async`, deprecated since 0.40.0, is removed
  in 1.0

PII and harmful-content filtering happen on the **output** side
(`OutputGuard`), and both guards run automatically on every
`Orchestrator.process` call while `BASELITH_ORCHESTRATOR_GUARDRAILS` is on.

### Indirect Prompt Injection (External Content)

`InputGuard` only sees the **user prompt**. Instructions hidden inside content
the agent fetches itself — web pages, tool output, documents — bypass it. The
`IndirectInjectionScanner` (`baselith/core/guardrails/indirect.py`) catches those:
zero-width/bidi unicode, instruction-bearing HTML comments, hidden CSS, and
agent-directed phrases.

Use `scan_external_content(...)` at every ingestion boundary. It is **log-only
by default** (returns content unchanged) and is already wired into the
framework's untrusted-content boundaries — external MCP tool results
(`MCPClient.call_tool`) and scraped pages (both web-scraper fetchers):

```python
from baselith.core.guardrails import scan_external_content

text = scan_external_content(tool_output, source=f"mcp_tool:{name}")
```

Sanitizing is **on by default**: invisibles and HTML comments are stripped from
flagged content before it reaches the model. Set
`BASELITH_SANITIZE_EXTERNAL_CONTENT=false` for legacy detection-only mode. See
[Guardrails](../core-modules/guardrails.md#indirect-injection-scanning).

The scanner reads text an attacker wrote, so its patterns must not give that
attacker a way to stall the process. The scans for HTML comments and for
exfiltrating markdown links use `str.find` instead of backtracking regular
expressions, and the code reviewer's secret-assignment pattern is possessive:
a 64 KB text made of one unclosed construct repeated takes milliseconds where
the expressions took seconds to more than twenty seconds on the event loop. A
`<!--` that is never closed is read as a comment to the end of the text, as a
browser does, so `sanitize()` removes everything after it and `scan()` can
flag a directive hidden there. See
[Guardrails › Linear-time scans](../core-modules/guardrails.md#linear-time-scans).

Agent output is external content too once it crosses to another agent. A crew
pastes each task's output into the next task's prompt, and a group-chat
moderator reads the transcript. By default that text goes in unchanged, as it
always did, until 2.0, when `protected` becomes the default. A value of `ORCHESTRATOR_CREW_HANDOFF` that is not one of `raw`, `protected` or `strict` is refused when a crew is built (`HandoffConfigError`) instead of falling back to `raw`. Set `ORCHESTRATOR_CREW_HANDOFF=protected` (or pass
`handoff=PROTECTED_HANDOFF` to a crew or a `LLMManagerSelector`) and every output
is bounded to the tool-output budget, scanned, and wrapped in the same
untrusted-content envelope tool results get, with the sentence that tells the
model what the envelope means. This is a layer, not a guarantee: small models were
measured to follow an instruction written inside an enveloped output. `strict`
(`handoff=STRICT_HANDOFF`) goes one step further and withholds each paragraph the
scan flags as an instruction to the model or an exfiltration link, which is what
stopped that obedience in the same measurement; it loses a legitimate paragraph
that quotes an injection phrase and does not catch what the scan does not
recognise. See
[Agent › Handing output from one task to the next](../core-modules/agent.md#handing-output-from-one-task-to-the-next).

### Log Injection (Untrusted Values in Log Lines)

Anything that reaches a log line from outside the process — plugin manifest
fields, filenames, header values — can carry newlines or terminal escapes and
forge additional log entries. `sanitize_log_value` (`baselith/core/utils/logsafe.py`)
escapes every non-printable character (`\n` becomes the literal `\x0a`, so the
evidence survives) and caps the length, keeping one record on one line. It is
applied at every boundary where outside text meets a log line — the plugin
gates and loader, the plugin admin API, the tenant router, and the `SafeLogger`
fallback in `baselith/core/observability/logging/_safe_logger.py`, which also replaces values whose
key marks them a secret:

```python
from baselith.core.utils import sanitize_log_value

logger.error("Refusing plugin %s: integrity check failed", sanitize_log_value(name))
```

It is stdlib-only by design — the plugin integrity and signature gates
(`baselith/core/plugins/integrity.py`, `baselith/core/plugins/signing.py`) use it before the
observability stack is available, and `PluginLoader` escapes every
manifest-supplied name it logs.

### Path Traversal (Plugin Identifiers)

A plugin identifier names a directory under the plugins root, and it arrives
from outside: an HTTP path parameter (`/api/plugins/{plugin_name}/reload`), a
CLI argument, a manifest field. `safe_plugin_path`
(`baselith/core/plugins/_resolve.py`) is the only sanctioned way to turn one into a
path — a whitelist on the identifier plus a containment check on the result:

```python
from baselith.core.plugins._resolve import safe_plugin_path

plugin_dir = safe_plugin_path(self.plugins_dir, plugin_name)  # ValueError if it escapes
```

Identifiers must match `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`, and the joined path
is canonicalised (`os.path.realpath`) and required to sit under the root, so a
symlink pointing outside is refused too. `PluginLoader.resolve_plugin_dir` and
`ResourceAnalyzer.get_plugin_metadata` both go through it; endpoints that
package a directory (`/api/plugins/export/publish`) apply the same
realpath-and-prefix check against `PLUGIN_PUBLISH_WORKSPACE_ROOT` and pass the
**validated** path downstream rather than the raw request value.

### Agent-Initiated Commerce Replay Protection

Signed mandate chains (`baselith/core/ap2/mandates.py`) authorize autonomous
purchases. **Replay protection is on by default**: `verify_chain(...)` consumes
each intent exactly once, so a valid signed chain cannot be re-submitted within
its expiry window. Passing `replay_guard=None` is the explicit opt-in to
stateless verification.

The default guard is resolved lazily by
`baselith.core.world_model.replay_guard.build_default_replay_guard()`: a Redis-backed
`RedisReplayGuard` (`SET key value NX EX`, atomic across workers and replicas)
when `CACHE_REDIS_URL` is configured, otherwise the process-local
`InMemoryReplayGuard` — which logs an ERROR in production, because with
`WEB_CONCURRENCY > 1` each worker keeps its own ledger and the same chain then
executes once *per worker*, and which a restart empties. The Redis guard is
**fail-closed**: an unreachable ledger raises `ReplayLedgerUnavailableError`
instead of reporting the intent as unused, since for a payment authorization
*unknown* must read as *refused*; so does a Redis that is configured
(`CACHE_BACKEND=redis`) but whose client cannot be built, which no longer falls
back to a per-process ledger. The ledger key names the signing key as well as
the intent id, so a third party who learns an id cannot burn the real user's
slot. A consumed intent stays on the ledger for as long as the intent can be
valid: an intent may not stay valid for more than 7 days
(`mandate_checks.MAX_INTENT_LIFETIME_SECONDS`, refused at signing and at
verification), and every number in a mandate must be finite (`nan` made an
`expires_at` that never expires). This code is library-only today (nothing in
the runtime calls `verify_chain` or `execute_payment`), so the behaviour change
reaches only intents longer than seven days and non-finite values.
Mandate signatures are decoded inside the verification boundary too — a non-hex
`signature_hex` from a peer raises `MandateSignatureError`, not a `500`.
See [AP2](../core-modules/ap2.md#replay-protection).

---

## Security Configuration

`SecurityConfig` enforces safety at startup via Pydantic validators:

| Setting                    | Default      | Notes                                                                                 |
| -------------------------- | ------------ | ------------------------------------------------------------------------------------- |
| `SECRET_KEY`               | `None`       | **Required** when `AUTH_REQUIRED=true`. Must be at least 32 chars. Uses `SecretStr`. |
| `ADMIN_PASS`               | `None`       | Uses `SecretStr`. Rejected at startup if set to `"password"`, `"changeme"`, or `"admin"`; in production also if it is the `__CHANGE_ME__` template placeholder, and if it is shorter than 16 characters while `ADMIN_PASS_HASHED` is unset. A plaintext password of 16 or more characters starts, with one `ERROR` log recommending `ADMIN_PASS_HASHED`. See [Admin Account Lockout](#admin-account-lockout). |
| `ADMIN_PASS_HASHED`        | `None`       | Argon2id (`$argon2id$…`) or PBKDF2-SHA256 (`pbkdf2_sha256$…`) hashed password, told apart by prefix. Preferred over `ADMIN_PASS`. |
| `API_KEYS_USER` / `API_KEYS_ADMIN` / `API_KEYS_JOB` | `[]` (empty) | Comma-separated keys, wrapped in `SecretStr` so they never appear in `repr()`, logs, or Sentry frames. |
| `ALLOW_ORIGINS`            | `[]` (empty) | Blocks all cross-origin by default. `["*"]` disables credentials for security. |
| `TRUSTED_HOSTS`            | `[]` (empty) | Allowlist for incoming `Host` headers. Empty means `TrustedHostMiddleware` is **not mounted** and the header goes unvalidated — production **refuses to boot** that way unless `BASELITH_ALLOW_UNVALIDATED_HOST=true`. Set it to the hostnames your reverse proxy serves. |
| `AUTH_REQUIRED`            | `true`       | Enforced by default. Even when set to `false`, admin/job/service routes still reject anonymous traffic. |
| `API_KEY_ENABLED`          | `true`       | Master switch for API-key authentication (legacy alias `SECURITY_API_KEY_ENABLED`). `false` rejects every API key. |
| `API_KEY_REVOCATION_FAIL_MODE` | `closed` | When the shared revocation denylist (Redis) is unreadable: `closed` rejects the key, `open` accepts it on process-local state — which un-revokes keys revoked elsewhere for the outage. |
| `API_KEY_PER_KEY_PRINCIPAL` | `true` | Authenticate each configured API key as its own principal (`<class>:<12 hex of its digest>`) so history, quota and audit separate per key. `false` restores one shared id per class (`user-api`, `admin-api`, `job-service`, `scoped-api`). |
| `<NAME>_FILE` | unset | Read a credential from a mounted file: `SECRET_KEY_FILE`, `ADMIN_PASS_FILE`, `ADMIN_PASS_HASHED_FILE`, `API_KEYS_USER_FILE`, `API_KEYS_ADMIN_FILE`, `API_KEYS_JOB_FILE`, `API_KEYS_SCOPED_FILE`, `JWT_SIGNING_KEY_FILE`, `JWT_KEYS_FILE`, `METRICS_PASSWORD_FILE`, `DATA_ENCRYPTION_KEYS_FILE` and `DB_PASSWORD_FILE`. The variable itself wins when both are set; an unusable file stops startup. See [Pluggable Secrets Backend](#pluggable-secrets-backend). |
| `ADMIN_USER`               | `admin`      | Username for the Basic-auth admin console and `/metrics` (paired with `ADMIN_PASS` / `ADMIN_PASS_HASHED`). |
| `PLATFORM_TENANT_ID`       | `default`    | Tenant whose credentials may operate the deployment-wide surfaces (plugin management and updates, the Backstage export, indexing, `/status`, the compliance registers, the retention sweep); any other tenant's credential gets `403`. Set a dedicated id in a multi-tenant deployment. Trimmed, non-empty, never `system`. See [Platform tenant](#platform-tenant). |
| `METRICS_AUTH_REQUIRED`    | `true`       | Require admin Basic auth on `GET /metrics` (and `/v1/metrics`). Disable only when the endpoint is reachable solely from the scrape network or the scraper sends credentials. |
| `METRICS_USERNAME` / `METRICS_PASSWORD` | `metrics` / `None` | Scrape-only `/metrics` credential, granting no other route. An empty or blank `METRICS_PASSWORD` is **unset**, never an empty password. It shares the admin lockout: a locked-out source gets `429` even with the right password. See [`GET /metrics`](../api/rest.md#get-metrics-prometheus-metrics). |
| `DB_RLS_TENANT_SCOPE` | `session` | How `DB_RLS_ENABLED` binds `app.tenant_id`: `session` (memoized per pooled connection) or `transaction` (each checkout is one transaction, transaction-local GUC). `DB_RLS_ENABLED=true` with `DB_PREPARED_STATEMENTS=false` and the `session` scope is refused at boot in every environment, because a transaction-mode pooler does not preserve a session GUC. See [Database](../core-modules/db.md#rls-and-connection-poolers). |
| `JWT_ISSUER`               | `APP_BASE_URL` | `iss` claim binding tokens to this deployment.                                       |
| `JWT_KEYS`                 | `None`       | Verification key ring `kid=key,...` enabling key rotation with no session loss — see [Auth](../core-modules/auth.md#key-rotation-without-logging-everyone-out). Held as `SecretStr`: under HS256 every ring entry can mint tokens, so the ring is redacted from `repr()`/dumps like `SECRET_KEY`. |
| `JWT_ACTIVE_KID`           | `None`       | Ring entry that signs new tokens (required with more than one key).                   |
| `JWT_SIGNING_KEY`          | `None`       | Private key for asymmetric signing; omit on verify-only services so they cannot mint. |
| `JWT_AUDIENCE`             | `None`       | Optional `aud` claim for token scoping.                                               |
| `JWT_STRICT_VALIDATION`    | auto         | Rejects any JWT missing `aud` or `iss`. Enabled automatically once `AUTH_REQUIRED=true` and both claims resolve; set explicitly to override. |
| `JWT_ALGORITHM`            | `HS256`      | JWS algorithm for access/refresh tokens. `HS256` signs with `SECRET_KEY`; an asymmetric choice (`EdDSA`/`RS256`/`ES256`) also needs `JWT_SIGNING_KEY` and `JWT_KEYS`. |
| `JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS` | `30` | Longest one login's refresh-token lineage may be rotated, counted from the login; `0` disables the cap. Rotation past it is refused and the user signs in again. See [Auth](../core-modules/auth.md#token-rotation-flow). |
| `JWT_ACCEPT_LEGACY_SECRET_KEY` | `true`   | With a `JWT_KEYS` ring configured, keep verifying kid-less tokens against `SECRET_KEY` (today's behaviour). Set `false` once the tokens minted before the ring have expired, so a leaked `SECRET_KEY` is retired by rotating through the ring; every kid-less token is then refused. Production logs a warning while a ring is configured and this is still `true`. Every HMAC `JWT_KEYS` entry must be at least 32 characters. |
| `AUTH_REVOCATION_CACHE_SECONDS` | `5` | **The staleness bound of a revocation.** A worker remembers, for at most this many seconds, that an API key was not on the denylist, that a local JWT verified, and that an OIDC token verified, instead of asking Redis on every request. A revocation made on **this** worker (`revoke_key`, `revoke_token`, `revoke_user_tokens`, `OIDCVerifier.revoke_token`/`revoke_user`) evicts the entry at once; one made on **another** worker, or directly in Redis, reaches this one within this many seconds. A read that fails is never remembered (the fail mode of `API_KEY_REVOCATION_FAIL_MODE` and the blacklist is unchanged), a denylisted key is read every time, and nothing is served past the token's own `exp`. `0` disables the cache (every request asks Redis); the maximum is `5`. See [Auth](../core-modules/auth.md#revocation-staleness-bound). |
| `AUTH_ACCESS_TOKEN_LIFETIME` | `3600`     | Access-token lifetime in seconds, minimum `60` (legacy alias `AUTH_SESSION_LIFETIME`). Refresh tokens keep 7 days. |
| `SECURITY_HEADERS_ENABLED` | `true`       | Enables CSP, HSTS, Permissions-Policy. Baseline headers are always active.           |
| `ENABLE_HSTS`              | `true`       | Adds `Strict-Transport-Security` header. Enabled by default. Disable only if TLS is not terminated upstream. |
| `HSTS_MAX_AGE`             | `31536000`   | `max-age` of the `Strict-Transport-Security` header, in seconds (one year). |
| `X_FRAME_OPTIONS`          | `DENY`       | `X-Frame-Options` value. |
| `CONTENT_SECURITY_POLICY`  | `None`       | Custom CSP value.                                                                     |
| `CROSS_ORIGIN_OPENER_POLICY` | `same-origin-allow-popups` | `Cross-Origin-Opener-Policy` value; severs `window.opener` with cross-origin windows while keeping OAuth/SSO popups opened by the console working. Empty omits the header. |
| `CROSS_ORIGIN_RESOURCE_POLICY` | `same-origin` | `Cross-Origin-Resource-Policy` value; blocks no-cors subresource loads of API responses from foreign origins (CORS-approved fetches are exempt). Use `same-site` for split api/app subdomains; empty omits the header. |
| `MAX_REQUEST_SIZE_BYTES`   | `10485760` (10 MiB) | Hard cap on inbound request body size. Bodies that advertise or stream beyond the cap are rejected with HTTP 413. Set to `0` to disable. |
| `MFA_ENABLED`              | `false`      | Opt-in TOTP second factor (RFC 6238); additive, no effect on existing auth paths until enabled. |
| `MFA_ISSUER`               | `BaselithCore` | Issuer label shown in the user's authenticator app. |
| `OIDC_ENABLED`             | `false`      | Verify non-local bearer tokens against an external OpenID Connect provider's JWKS. Opt-in; local JWT/API-key auth is unaffected. |
| `OIDC_ISSUER` / `OIDC_AUDIENCE` | `None`  | Expected `iss` / `aud` of the provider's tokens. |
| `OIDC_JWKS_URL`            | `None`       | Explicit JWKS endpoint; unset, it is discovered from `{issuer}/.well-known/openid-configuration`. The issuer, this URL and the discovered `jwks_uri` must be `https` (plain `http` only for a loopback host), and the discovery document's `issuer` must equal `OIDC_ISSUER`. |
| `OIDC_JWKS_MAX_AGE_SECONDS` | `3600`      | Longest the cached JWKS is served without a refresh (minimum `60`), so a key the provider withdrew stops verifying without a restart. Past it the old set keeps serving while one background fetch replaces it (a slow provider never stalls a request); if the provider is unreachable each failure is logged at ERROR and the last known set serves up to a 24 h hard ceiling (twice this value if longer), after which tokens are refused. |
| `OIDC_ALGORITHMS`          | `RS256`      | Comma-separated list of accepted signature algorithms. |
| `OIDC_USERNAME_CLAIM` / `OIDC_ROLES_CLAIM` / `OIDC_SCOPES_CLAIM` | `sub` / `roles` / `scope` | Claims identity, roles and scopes are read from. |
| `OIDC_TENANT_CLAIM`        | `None`       | Claim carrying the tenant id, when the IdP issues one. When set, a token without it is **refused** (generic 401) instead of landing in the `default` tenant. |
| `OIDC_DEFAULT_ROLE`        | `user`       | Role assigned when no mapped role is present. |
| `OIDC_ROLE_MAP`            | `{}` (empty) | IdP role → BaselithCore role, as `idp-admins:admin,idp-users:user`. |

Generate a secure secret key:

```bash
python -c "import secrets; print(secrets.token_urlsafe(64))"
```

!!! danger "Environment Files"
    `.env` files are **gitignored** and must never be committed. Use `.env.example` as a template.

### Hardening Environment Flags

These flags live outside `SecurityConfig` and harden specific subsystems. All
default to a non-breaking posture; enable the stricter ones in production.

| Variable | Default | Effect |
| -------- | ------- | ------ |
| `BASELITH_SANITIZE_EXTERNAL_CONTENT` | **on** | Strip invisibles/bidi/HTML comments from flagged fetched content (tool output, scraped pages). Set `false` for legacy detection-only mode. |
| `BASELITH_ORCHESTRATOR_GUARDRAILS` | **on** | Input validation (regex, pre-budget) + output PII/harmful-content filtering on every `Orchestrator.process` call. Set `false` to bypass for trusted internal traffic. |
| `BASELITH_REQUIRE_SIGNED_PLUGINS` | off; **on** in `configs/.env.production` and the Helm production values | Strict mode (all environments): reject plugins lacking a verified `integrity_sha256`. Also demands the **current** hash surface (`V5_MANIFEST`) — a digest computed against any superseded surface is refused until the plugin is re-signed. |
| `BASELITH_ALLOW_UNSIGNED_IN_PROD` | off | **Production is fail-closed by default** — an unsigned plugin (no `integrity_sha256`) is refused at load. Set this to allow unsigned plugins in production (insecure; logs a CRITICAL). Outside production, unsigned plugins always load. |
| `BASELITH_SKIP_INTEGRITY_CHECK` | off | Dev-only escape hatch; skips hash verification. **Ignored in production** (and when strict mode is on). |
| `BASELITH_REQUIRE_PLUGIN_SIGNATURES` | off | Publisher-authenticity gate: refuse any plugin whose `integrity_sha256` is not signed (`signature_ed25519` in the manifest) by a **usable** trusted key — neither revoked nor expired. The hash proves the tree matches the manifest; the Ed25519 signature proves **who** published it. Sign with `scripts/sign_plugin_ed25519.py`. |
| `BASELITH_PLUGIN_TRUST_ROOTS` | unset | Legacy form: comma-separated hex-encoded Ed25519 public keys trusted to sign plugins (generate with `scripts/sign_plugin_ed25519.py keygen`). No key identity, no expiry, no revocation — prefer the trust store below. |
| `BASELITH_PLUGIN_TRUST_STORE` | unset | Path to a JSON trust store carrying key identity, expiry and revocation — see [Plugin trust store](#plugin-trust-store). Merged with the roots above; a store entry for the same key **wins**, so revoking works even while the key is still listed there. |
| `BASELITH_DISABLE_PLUGIN_ENTRY_POINTS` | off | Consider only the `plugins/` directory and ignore every installed distribution advertising the `baselith.plugins` entry-point group. For a deployment that wants exactly the trees it shipped and nothing a transitive dependency might advertise. |
| `BASELITH_PLUGIN_LOAD_GATES` | `warn` | What happens on a running host to a plugin whose declared core bounds exclude this core, or whose config breaks its own JSON Schema: `warn` loads it, logs a warning and lists the violation in its state; `enforce` refuses it. `enforce` becomes the default in a later release. See [Load-time Admission Gates](../core-modules/plugins.md#load-time-admission-gates). |
| `BASELITH_ENFORCE_PLUGIN_COMPAT` / `BASELITH_ENFORCE_PLUGIN_CONFIG` | **on** | One gate each: `false`/`0`/`no`/`off` makes it a warning whatever the stage above, and in the bulk loader, which otherwise skips the plugin. For the time a manifest is being corrected. |
| `BASELITH_PLUGIN_PERMISSIONS` | `warn` | How strictly a plugin's declared `permissions:` block is applied: `off` (parsed, never consulted), `warn` (a call outside the declared set is logged once and proceeds), `enforce` (refused, also when the declaration cannot be read). Any other value means `enforce` and is logged as an error. Integrity proves *which code* runs; this decides what it may do. Egress, `tools` and `secrets` are enforced at their chokepoints; `filesystem` is documentation only. A plugin that declared **nothing** is never refused, even under `enforce`. The `enterprise-secure` [run profile](../core-modules/orchestration.md#run-policy) enforces declarations whatever this says — see [Packaging › Permissions](../plugins/packaging.md#permissions). |
| `BASELITH_WORKFLOW_VERSION_PINNING` | **`enforce`** | A durable workflow run is pinned to the definition it started on (declared version + structural fingerprint). `enforce` fails a resume whose definition changed mid-flight rather than replaying recorded outputs into an edited graph; `warn` logs and continues; `off` records the pin but ignores mismatches. Safe as a default because a run with no pin gets one on first sight and cannot mismatch retroactively. |
| `WORKFLOWS_AUTONOMY_LEVEL` | empty (off) | Approval policy of catalog workflow runs: `supervised`, `semi_autonomous` or `fully_autonomous`. Empty keeps every workflow as it was (no node is held for approval). Set, a run carries a policy at that level with its durable checkpoint as the approval channel, and `HTTP` nodes that write (any method but `GET`/`HEAD`/`OPTIONS`) and `CODE` nodes ask for approval like `TOOL` nodes do (decide through `/approvals`, then resume). A value that is not one of the three is read as `supervised`, never as "off". |
| `BASELITH_BROWSER_ALLOW_INTERNAL` | off | Allow the browser agent (navigation + sub-resource requests) to reach loopback/private hosts (trusted local dev only). |
| `WEBHOOK_ALLOW_INTERNAL` | off | Allow outbound webhook dispatch (`baselith.core.webhooks`) to target loopback/private/link-local hosts. |
| `A2A_ALLOW_INTERNAL_ENDPOINTS` | **dev on / prod off** | `A2AClientConfig.allow_internal_endpoints` default. Unset, it is environment-aware: allowed in development (meshes commonly run peer agents internally), denied in production (a peer endpoint cannot be steered at cloud metadata/Redis/Postgres). An explicit `true`/`false` overrides in both directions — set `true` to opt a private-mesh production deployment back in. |
| `MCP_ALLOW_INTERNAL_ENDPOINTS` | off | Allow the MCP Streamable HTTP client transport (`baselith.core.mcp.http_client_transport`) to reach loopback/private hosts. |
| `BASELITH_A2A_SHARED_SECRET` | unset | Enable HMAC-SHA256 signing of A2A traffic: the client signs every request (timestamp + single-use nonce bound into the MAC, so captured requests cannot be replayed even within the skew window) and the A2A router rejects unsigned/invalid/replayed requests with 401. The nonce is **required**: a signed request without one is refused. Set the same value on all peers. Unset = unauthenticated (a CRITICAL log fires in production). |
| `BASELITH_A2A_ALLOW_LEGACY_NONCELESS` | off | **Deprecated compatibility window**: accept signed A2A requests without a nonce (pre-nonce peers). Their MAC is valid but replayable within the skew window, so enabling logs a CRITICAL. Turn on only while upgrading a mesh, then remove. |
| `BASELITH_LOCKOUT_FAIL_OPEN` | off | When Redis is unreachable in production, admin lockout **fails closed** (privileged auth returns 503) because per-replica in-memory counters are defeated by rotating replicas. This covers both a Redis that fails mid-request and one that was never reachable at all, so the client was never built — the second case used to drop silently to per-process counting for the life of the process. Only applies when `CACHE_BACKEND=redis` is actually declared: a deployment with no Redis runs the in-process counter by design. Set true to prefer availability over the control. |
| `BASELITH_ALLOW_UNBOUND_JWT` | off | Production with `AUTH_REQUIRED=true` refuses to start when JWTs carry no `iss`/`aud` binding (cross-environment token replay). Set true to accept the risk explicitly. |
| `DOCS_ENABLED` | auto | Force `/docs`, `/redoc`, `/openapi.json` on or off. Auto = off in production, and off when auth is enforced but no `ENVIRONMENT`/`APP_ENV` was declared — a config shape that smells like a forgotten prod env var, and one that now arms the full assumed-production posture rather than just the docs gate (see [What counts as production](#what-counts-as-production)). |
| `MCP_ALLOWED_COMMANDS` | `python,python3,node,npx,uvx,uv,deno,bun,bunx` | Allowlist of executable names (exact match) `MCPClient` may spawn for stdio servers; others, and shells/exec-wrappers always, are rejected. Naming an interpreter does not allow `-c`/`-e`/remote code: scripts must sit in `MCP_STDIO_ALLOWED_DIRS` (empty by default), see [Command Allowlist](../core-modules/mcp.md#command-allowlist). |
| `MCP_HTTP_REQUIRED_SCOPE` | `mcp:invoke` | Capability an authenticated caller must hold to reach the Streamable HTTP MCP endpoint (`403` + JSON-RPC `-32002` without it). The `admin`, `service`, `user` and `job` roles carry it by default; scoped API keys and `guest` do not. Empty disables the check. |
| `MCP_HTTP_RATE_LIMIT_PER_MINUTE` | `120` | Per-identity request budget for the MCP endpoint (`tenant:user_id`, or the peer address when `MCP_HTTP_REQUIRE_AUTH=false`). Over budget → `429` + JSON-RPC `-32003`. `0` disables the limit. |
| `BASELITH_MARKETPLACE_ALLOW_HTTP` | off | Permit a plaintext `http://` marketplace registry on non-loopback hosts (MITM risk — trusted networks only). HTTPS and `file://` are always allowed. |
| `BASELITH_MARKETPLACE_ALLOW_INTERNAL` | off | Permit a marketplace registry URL whose host resolves to a loopback/private/link-local/metadata address. Default-deny (SSRF guard) — set only for a trusted on-prem/air-gapped registry. |

!!! note "SSRF opt-out flags at a glance"
    `BASELITH_BROWSER_ALLOW_INTERNAL`, `WEBHOOK_ALLOW_INTERNAL`,
    `A2A_ALLOW_INTERNAL_ENDPOINTS`, and `MCP_ALLOW_INTERNAL_ENDPOINTS` are the
    four environment knobs that flip a
    component's `SsrfPolicy.allow_internal` — see [SSRF: connection
    pinning](#ssrf-connection-pinning) below for what each guards and
    `BASELITH_MARKETPLACE_ALLOW_INTERNAL` above for the plugin-registry
    equivalent. Four of the five default **off** in every environment;
    `A2A_ALLOW_INTERNAL_ENDPOINTS`, when unset, is the lone environment-aware
    knob — permissive in development, deny in production.

!!! note "JWT algorithm safety"
    `JWTHandler` rejects the `none` algorithm at construction (disabled
    signature verification — the JWT downgrade attack), requires the `exp`
    claim on every verified token (a token without expiry could never be
    blacklisted), and accepts the signing key as `SecretStr` so the plaintext
    is not unwrapped until the last moment. Successful verifications are cached
    in-process for a short window (≤5s, never past the token's own `exp`) to
    skip the signature check and Redis blacklist round-trip on repeated
    requests. The cache is a bounded LRU (8192 entries) so a burst of distinct
    valid tokens — rotation or token spray — cannot grow it without limit.
    Revoking a token evicts its entry immediately in-process; the short TTL
    bounds staleness across other workers.

## Container Hardening

In production, the compose stack applies extra runtime restrictions to reduce post-compromise blast radius:

- `no-new-privileges:true` is enabled on the main application, data, and observability containers.
- Ambient Linux capabilities are dropped for non-privileged services.
- The Nginx gateway runs with a read-only root filesystem and dedicated `tmpfs` mounts for runtime state.
- Internal services are segmented across dedicated Docker networks.
- TLS termination is expected to happen upstream, so certificate lifecycle is managed outside this application stack.
- The observability profile ships **no default Grafana credential**: `compose.yaml` requires `GRAFANA_ADMIN_PASSWORD` (compose aborts when unset) instead of falling back to `admin`/`admin` — a reachable Grafana on the default credential is an instant takeover of every dashboard and datasource.
- `REDIS_PASSWORD` arms `--requirepass` on the FalkorDB/Redis service through the image's `REDIS_ARGS` environment variable — never a `command:` override, which would bypass the FalkorDB entrypoint and stop the graph module from loading. It is **required** in `compose.prod.yaml` (like `DB_PASSWORD`) and optional in the single-host `compose.yaml`; `configs/.env.production` embeds it in `CACHE_REDIS_URL`/`QUEUE_REDIS_URL`/`GRAPH_DB_URL`, and the healthcheck authenticates through `REDISCLI_AUTH`. Without it, any container on the network (and any host process via the loopback publish) has full RW access to cache, queues (pickled RQ jobs), and rate-limit counters.
- `QDRANT_API_KEY` is **required** in `compose.prod.yaml`: it becomes the Qdrant server's `QDRANT__SERVICE__API_KEY` and the key the app sends. Qdrant has no authentication otherwise, so anything on `app_net` could read, overwrite or drop the RAG corpus and long-term memory. Set `QDRANT_HTTPS=true` against any instance reached over a network you do not control.
- The nginx gateway applies per-client `limit_req` / `limit_conn` zones (generous for the API, 30 r/min on `/admin` and `/api/auth/*`, concurrency-only on streams) and answers `429` — see [Deployment → Nginx Configuration](deployment.md#nginx-configuration).

The main residual risk is intentionally pushed out of this compose stack: the sandbox daemon should run on a dedicated external host or node, not inside the main production application deployment. The default single-host `compose.yaml` applies the same rule — the Docker-in-Docker daemon needs `privileged: true` (root-equivalent on the compose host), so it lives in the opt-in `compose.sandbox.yaml` overlay and joins the stack only via `docker compose -f compose.yaml -f compose.sandbox.yaml up -d`. See [Deployment › Opt-in sandbox overlay](deployment.md#opt-in-sandbox-overlay-single-host).

## Supply-Chain Security

Dependencies and source are continuously scanned in CI; findings surface under
the repository's **Security → Code scanning** tab.

| Layer | Tool | What it covers |
| ----- | ---- | -------------- |
| SAST | **CodeQL** (`.github/workflows/codeql.yml`) | Python + JavaScript/TypeScript, `security-extended` queries, on push/PR and weekly |
| SAST | **Semgrep** (`.github/workflows/semgrep.yml`) | OSS rulesets `p/python`, `p/security-audit`, `p/secrets` (no token); report pass for every severity, then a blocking `--severity ERROR --error` pass |
| Dependency CVEs / SBOM | **Trivy** + **CycloneDX** (in `ci.yml`) | Vulnerability scan and a generated software bill of materials |
| Dependency updates | Manual, gated by CI | Automated bump PRs are deliberately off: `pip-audit` (on the base install **and** on the locked set with every non-conflicting extra, so torch/transformers/pypdf/playwright are covered) and Trivy block on known vulnerabilities, so a CVE surfaces as a red build rather than a queue of PRs. Version ceilings stay a reviewed decision — `anthropic` is capped `<1.0`, `openai` `<3.0` in `pyproject.toml` |
| Container image CVEs | **Trivy** (`image_build` in `ci.yml`, `scan` in `release-image.yml`) | The image is built and scanned on every PR that touches its inputs (`Dockerfile`, `.dockerignore`, `pyproject.toml`, `uv.lock`), and again at release **before any tag is created**. Fixable HIGH/CRITICAL blocks; every **fixable** MEDIUM-and-up finding goes to the Security tab under the `container-image` category. Findings with no fixed version are not reported: they cannot be acted on from this repository, and the image's last layer applies Debian's security updates, so a fix is picked up by the next build the day it ships |
| Package provenance | Sigstore attestations (`build_dist` → `attest_dist` → `publish_pypi` in `ci.yml`) | The wheel and the sdist are built from the release tag by hash-pinned tools, in a job that can write nowhere and cannot sign; a second job that runs no fetched code attests build provenance and the CycloneDX SBOM; PyPI receives them through trusted publishing. A release whose version is not the one in the tagged tree is refused before the tag exists. Verify with `gh attestation verify` — see [Publishing](publishing.md#verifying-a-release) |
| Image provenance | **cosign** + SLSA (`release-image.yml`) | Keyless-signed images with provenance and SBOM attestations, published on every release. `RELEASE_IMAGE_DISABLED=true` is the kill switch; `workflow_dispatch` cuts one on demand for a release tag. The tag is resolved once to a commit that must already be part of `main`, every job builds that commit, and `latest` plus the major and minor tags only ever move forward (re-running an older release publishes its exact tag only) |

CodeQL runs in **report mode** — it publishes findings without failing the
build. Semgrep and Trivy each run **twice**: a report-only pass that feeds the
Security tab (Semgrep without `--error`; Trivy `--scanners vuln,secret,misconfig
--exit-code 0`, uploaded as SARIF), then a blocking pass — Semgrep
`--severity ERROR --error`, Trivy `--scanners vuln --severity HIGH,CRITICAL
--exit-code 1` for anything not accepted in `.trivyignore.yaml`. A new
HIGH/CRITICAL dependency CVE is therefore a red build, the same posture as
`pip-audit`; IaC and secret findings stay visible without gating.

<!-- markdownlint-disable MD046 -->
<!-- The admonition below has more than one paragraph, so its continuation is
     indented by four spaces; markdownlint reads that as an indented code
     block. -->

!!! note "The image CVE gate runs before the tag exists, not after"
    It used to be the last step of the job that publishes the image, which made
    it a report rather than a gate: by the time it failed, `imagetools create`
    had already pointed the release tag and `latest` at the vulnerable index,
    so every `docker pull` and `helm install` resolved it while the release sat
    red. Nobody could fix that without cutting another release — which is how
    the whole image pipeline ended up switched off for several versions.

    The scan is now its own job between the per-architecture builds and the
    manifest merge. A finding means the merge never runs, so no tag is ever
    created; what the build legs pushed is a pair of untagged digests that no
    consumer resolves. Only `linux/amd64` is scanned: both platforms start from
    the same pinned base digest and install the same `uv export --frozen` set,
    and Trivy matches findings by package name and version rather than by
    compiled artifact.

<!-- markdownlint-enable MD046 -->

`.trivyignore.yaml` is the single accepted-risk register for both scanners.
Trivy reads it directly; `pip-audit` takes advisory ids on the command line, so
the CI step generates them with `scripts/audit_ignores.py`. That script drops an
entry the day its `expired_at` passes, which is what stops an exception from
outliving the argument that justified it: once the date is gone the CVE is
reported again and the build goes red until the entry is renewed, or the
dependency is finally fixed and the entry deleted.

<!-- markdownlint-disable MD046 -->
<!-- The tables below sit inside an mkdocs admonition, so they are indented by
     four spaces. markdownlint has no notion of admonitions and reads that
     indentation as a code block, which MD046 then reports as the wrong style.
     Scoped to this block: the content is a table, not code. -->

!!! info "Scanner baseline: accepted findings live in config, not in comments"
    Inline markers (`# codeql[...]`, `# nosemgrep`) document a decision next to
    the code, but only Semgrep acts on them — the CodeQL CLI dropped
    `--sarif-include-alertsuppressions`, and a dismissal in the Security tab
    does not reach a local or IDE run. So the accepted findings are declared in
    the repository instead:

    | File | Role |
    | ---- | ---- |
    | [`.github/codeql/codeql-config.yml`](https://github.com/baselithcore/baselithcore/blob/main/.github/codeql/codeql-config.yml) | `paths-ignore` for code that is not part of the shipped product (`templates/`, `examples/`, `backstage-portal/`, Alembic revision modules) and the reviewed exclusions as `query-filters`. Language-agnostic: it applies to the Python, JavaScript and Actions runs alike. |
    | [`.github/codeql/baselithcore.qls`](https://github.com/baselithcore/baselithcore/blob/main/.github/codeql/baselithcore.qls) | The Python entry point for local and IDE runs — same suite, same exclusions, so a local scan matches CI instead of resurrecting accepted findings. |
    | [`.semgrepignore`](https://github.com/baselithcore/baselithcore/blob/main/.semgrepignore) | The same path set for Semgrep. **Note:** this file *replaces* Semgrep's built-in ignore list, so the defaults (tests, vendored trees, build output) are restated in it. |

    CI runs **`security-extended`**, not `security-and-quality`. The quality half
    duplicates a layer this repo already gates with a ratchet — ruff, mypy and
    the checks under `scripts/` — and produced ~400 style findings that buried
    the security signal; `security-extended` runs *more* security queries than
    the default suite, which is the half worth having. The one quality family
    ruff cannot see is import cycles: those queries are listed, commented out,
    in the `.qls` with the command to run them on demand.

    Three queries are excluded, each with a compensating control:

    | Query | Why | What still catches it |
    | ----- | --- | --------------------- |
    | `py/weak-sensitive-data-hashing` | `baselith/core/security/digest.py` indexes **random tokens** (API keys, JWTs), not passwords | the operator password goes through PBKDF2-SHA256 (`baselith/core/middleware/_admin_credentials.py`); `SecurityConfig` warns on short API keys |
    | `py/stack-trace-exposure` | the MCP spec requires a human-readable `message` on every JSON-RPC error, and the text is written by this codebase | the A2A and quota paths return fixed messages; no third-party exception text is returned anywhere |
    | `js/clear-text-storage-of-sensitive-data` | the operator console keeps the API key the operator pastes in `sessionStorage`; a client-held bearer credential has no more-secure browser store (httpOnly cookies need a server-side session the console does not have) | the key is write-only in the UI — never read back into the DOM, dropped when the tab closes — and `API_KEYS_SCOPED` bounds what a leaked key can reach |

    Adding a fourth exclusion is a review decision, not a convenience: state the
    compensating control in both files or fix the finding.

<!-- markdownlint-enable MD046 -->

<!-- markdownlint-disable MD046 -->
<!-- The fenced block below sits inside an mkdocs admonition, so it is indented
     by four spaces; markdownlint reads that as an indented code block. -->

!!! note "The base image is pinned by digest *and* patched at build time"
    The `Dockerfile` pins `python:3.12-slim` by digest, so the same Dockerfile
    at the same commit builds from the same base — including the same Debian
    package set. That second half is the catch: Debian keeps publishing
    security updates against a frozen set, and refreshing the digest does not
    necessarily collect them, because the upstream image is only rebuilt on its
    own schedule. A pin left alone therefore accumulates distro CVEs until the
    Trivy gate in `release-image.yml` refuses to publish a release.

    So the runtime stage runs `apt-get upgrade` on top of the pinned base. The
    two answer different questions: the digest decides which base a build
    starts from, the upgrade decides that the build does not ship known holes in
    it. The interpreter is unaffected — `python:3.12-slim` compiles Python from
    source, so apt never touches it.

    It is the **last** step of the stage, and the position is load-bearing.
    Docker keys a `RUN`'s cache on the command string and the parent layer, not
    on what the apt archive holds today, so an upgrade near the top of the stage
    stayed cached for as long as the base digest did — it ran once and never
    again, and forcing it would have meant rebuilding the 1.89GB dependency copy
    and the 1.39GB Chromium install below it. Last, it sits downstream of the
    source `COPY`s, which change on every release because semantic-release
    rewrites `baselith/core/_version.py`; the layer is therefore rebuilt every release
    for free and is the only one that is. It also sits downstream of the ~60
    apt packages the Chromium step installs, which an upgrade placed earlier
    could never reach — on a fresh build that costs nothing, since apt installs
    those with the archive's security updates already in, but on a release
    whose Chromium layer comes from a months-old cache those packages are
    frozen at the day it was built. Re-tagging an unchanged tree reuses the
    layer, which is the honest limit of the arrangement.

    The same layer upgrades **pip**. `python:3.12-slim` ships pip 25.0.1 in
    `/usr/local`, and that copy is the runtime pip (`baselith plugin deps
    install` runs `sys.executable -m pip`), so it cannot be removed; 25.0.1
    carries five advisories fixed by 26.2.0. The deps stage upgrades its own
    pip, but its `/usr/local` never reaches the runtime image. The Dockerfile
    sets a floor (`pip>=26.2.0`), not a pin, so it floats with the apt upgrade.

    That upgrade makes the image scan **louder**, and the reason is worth
    knowing before someone reads it as a regression. pip 26 ships a CycloneDX
    SBOM of its own vendored tree at `pip/_vendor/bom.cdx.json`; Trivy reads it
    and reports all 19 vendored components as installed packages. pip 25.0.1
    has no such file, so the same tree scanned clean. Measured on the bare base
    image: no Python findings before the upgrade, two after — a real one
    (`msgpack`, vendored and inside its advisory's range at 1.1.0 under pip
    25.0.1 too, simply invisible) and a phantom (`setuptools`, listed in the
    SBOM as a build requirement but with no code on disk). Both are declared in
    `.trivyignore.yaml` with the measurements; the upgrade added visibility,
    not exposure.

!!! note "The browser's apt packages are listed, not delegated"
    The runtime stage used to run `playwright install --with-deps`. That flag
    installs Playwright's generic `chromium` package set plus its `tools` set,
    sized for the full browser and for headed runs — on Debian 13 that meant
    `libcups2t64` (and avahi behind it), `xvfb`, `xserver-common` and X11
    bitmap fonts, ~110 packages in all. The cups/avahi/xorg group alone carried
    37 Debian CVEs with no fixed version, in code nothing in the container can
    reach: the only binary installed is the headless shell, `ldd` on it names
    no libcups, and there is no X server to serve.

    The Dockerfile now lists Playwright's own `chromium` list for `debian13`
    minus `libcups2t64`, and its `tools` list minus `xvfb` and
    `xfonts-scalable`. `libasound2t64` stays — `headless_shell` links
    `libasound.so.2` directly and Playwright's launch preflight refuses to
    start without it. Two guards keep the list honest: that preflight names
    any missing package at launch, and `image_build` in `ci.yml` launches the
    browser inside the built image on every PR that touches the Dockerfile.
    The unit test `test_image_lists_the_browser_apt_packages_itself` pins the
    shape.

    The trade is that the runtime layer is no longer bit-identical from one day
    to the next, which is why the release pipeline scans the image it **pushed**
    rather than trusting the one it built. When bumping the digest, check the
    candidate first:

    ```bash
    trivy image --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed \
        python:3.12-slim@sha256:<candidate>
    ```

<!-- markdownlint-enable MD046 -->

!!! note "Scan scope: the Backstage portal is excluded from the Trivy dependency scan"
    `backstage-portal/yarn.lock` is skipped by the Trivy filesystem scan
    (`--skip-files` in `ci.yml`). The developer portal is a **vendored, dev-only
    tool** — it is not part of the published `baselith-core` wheel or the release
    container image — and its transitive npm tree is authored upstream by
    Backstage. That tree carries advisories we cannot resolve without a Backstage
    release, most notably the abandoned **`vm2`** package (no patched version
    exists; it is a build-time transitive of
    `@backstage/config-loader → typescript-json-schema`). Scanning it produced
    ~70 unactionable Code-scanning alerts that drowned out real signal for the
    shipped product, so its lockfile is an accepted exclusion. Secret and
    misconfig scanning of the portal source is unaffected — only its lockfile is
    skipped.

### Plugin trust store {#plugin-trust-store}

`integrity_sha256` proves the tree matches what was signed; `signature_ed25519`
proves **who** signed it. The set of publishers a deployment accepts comes from two
sources (`baselith/core/plugins/signing.py`), merged:

| Source | Shape | Limits |
| ------ | ----- | ------ |
| `BASELITH_PLUGIN_TRUST_ROOTS` | Comma-separated hex public keys | No identity, no expiry, no revocation |
| `BASELITH_PLUGIN_TRUST_STORE` | Path to a JSON file | Key id, expiry and revocation per key |

```json title="trust-store.json"
{
  "keys": [
    {
      "key_id": "release-2026",
      "public_key_hex": "4f2c…<64 hex characters>",
      "not_after": "2027-01-01T00:00:00Z"
    },
    {
      "key_id": "leaked-2026",
      "public_key_hex": "9ab1…<64 hex characters>",
      "revoked": true
    }
  ]
}
```

| Key | Required | Meaning |
| --- | -------- | ------- |
| `public_key_hex` | ✅ | Raw 32-byte Ed25519 public key, 64 hex characters. A different length is skipped with an ERROR. |
| `key_id` | ❌ | Operator-facing label, quoted in refusal logs. Defaults to the first 16 hex characters of the key. |
| `not_after` | ❌ | ISO-8601 instant after which the key stops verifying. Absent or empty means no expiry; a **naive** value is read as UTC. |
| `revoked` | ❌ | `true` refuses the key immediately, regardless of `not_after`. |
| `plugins` | ❌ | List of plugin names the key may sign for. Absent or `null` means any plugin. A malformed value is read as an **empty** scope — the key signs for nothing — so a typo cannot widen trust. |

A bare JSON list is accepted in place of the `{"keys": [...]}` wrapper.

Three behaviours are worth being explicit about, because they are what makes the
store usable in an incident:

- **Revocation beats the legacy env var.** The merge is keyed by public key and a
  store entry replaces the env-derived one, so revoking a key takes effect even
  while it is still listed in `BASELITH_PLUGIN_TRUST_ROOTS`.
- **Everything fails closed.** A missing, unreadable or malformed store logs an
  ERROR and yields *no* keys — with `BASELITH_REQUIRE_PLUGIN_SIGNATURES=true` that
  refuses every plugin. A `not_after` that will not parse is treated as **already
  expired**, never as "no expiry".
- **Refusals name the key.** When a signature fails, the loader checks it against
  the revoked and expired entries and, on a match, logs that the signature was
  produced by trust store key `leaked-2026`, which is revoked. Revocation doing its
  job reads very differently from tampering.
- **A scoped key vouches only for its plugins.** A `plugins` scope limits one
  compromised publisher key to the plugins it publishes. A valid signature from a
  usable key scoped to *other* plugins is refused and logged as such. The same
  per-plugin lookup is used by the overlay loader and by the plugin-update
  checker and executor.
- **The store must not be shared-writable.** A store file that is group- or
  world-writable loads **no** keys (ERROR log) until it is owner-writable only
  (`chmod 0644` or `0600`): anyone who can write it can add a trust root.

The public API is `load_trust_store(path=None)` (every well-formed entry, usable or
not), `load_trusted_keys()` (env roots merged with the store) and
`load_trust_roots(plugin_name=None)` (usable hex keys only; with a plugin name,
only the keys whose scope covers it — unchanged behaviour when only the env var is
set). `TrustedKey.rejection_reason()` returns `"revoked"`,
`"expired on <timestamp>"` or `None`.

!!! danger "A pre-V5 signature does not cover the manifest"
    Signature enforcement on its own still accepts a signature computed against a
    superseded hash surface, and nothing before `V5_MANIFEST` covered the manifest —
    so a plugin's declared `permissions:` (egress, tools, secrets) could be widened
    without breaking its hash or its publisher signature. Re-sign your plugins at V5
    (`python scripts/sign_changed_plugins.py --all`), and/or set
    `BASELITH_REQUIRE_SIGNED_PLUGINS=true`, which refuses every superseded surface.
    See [Packaging › Hash surface generations](../plugins/packaging.md#hash-surface-generations).

## Secrets Management

**Never hardcode secrets in code**. Always use the configuration system.

### Correct Configuration

```python
# ✅ Correct: use config
from baselith.core.config import get_security_config

config = get_security_config()
secret = config.secret_key

# ✅ Correct: use environment variables
import os
api_key = os.environ.get("EXTERNAL_API_KEY")
```

### Anti-Patterns to Avoid

```python
# ❌ NEVER do this
JWT_SECRET = "my-super-secret-key"  # Hardcoded!

# ❌ NEVER commit .env files with real secrets
# .env in repo with: OPENAI_API_KEY=sk-xxxxx

# ❌ NEVER log secrets
logger.info(f"Using API key: {api_key}")  # NO!
```

!!! note "LLM provider credentials stay wrapped"
    The OpenAI, Anthropic, and HuggingFace providers store their API key as a
    `SecretStr` internally and unwrap it only at the SDK client boundary
    (`AsyncOpenAI(api_key=...)`, etc.). The plaintext never lives as a bare
    instance attribute, so a provider object captured in a traceback or Sentry
    frame does not leak the credential.

!!! note "Connection strings are redacted on every dump"
    A DSN carries its credential inline (`redis://:pw@host`,
    `postgresql://user:pw@host`), so `SecretStr` is the wrong shape for it —
    call sites need the usable string. `StorageConfig` therefore redacts at the
    *serialization* boundary instead: `repr()`, `model_dump()` and
    `model_dump_json()` strip the `user:password@` userinfo from
    `DATABASE_URL`, `DB_REPLICA_URL`, `GRAPH_DB_URL`, `CACHE_REDIS_URL` and
    `QUEUE_REDIS_URL`, keeping only scheme/host/port/path. Those three surfaces
    are what reaches config breadcrumbs, debug output and Sentry frames;
    attribute access still returns the credentialed value. For the same reason
    `conninfo` is a plain `@property`, not a `computed_field` — as a computed
    field the assembled DSN would be dumped with the password in clear,
    defeating the `SecretStr` on `DB_PASSWORD`. `RedisCacheConfig.url`
    (`baselith/core/config/cache.py`, env `CACHE_REDIS_URL`) and
    `TaskQueueConfig.redis_url` / `queue_redis_url`
    (`baselith/core/config/task_queue.py`, env `TASK_QUEUE_REDIS_URL` /
    `QUEUE_REDIS_URL`; the runtime reads the real value through
    `get_redis_url()`) follow the identical contract.

### Pluggable Secrets Backend

Two mechanisms keep credentials out of the environment, and they cover different
things.

**`SECRETS_BACKEND` supplies connector credentials** — what `get_secret()` returns,
which is how `CONNECTOR_<NAME>__<FIELD>` credentials and anything a plugin asks
for reach the process. By default they resolve from environment variables
(unchanged behaviour); switch to mounted Docker/Kubernetes secrets without code
changes:

```bash
SECRETS_BACKEND=file
SECRETS_DIR=/run/secrets        # get_secret("X") reads /run/secrets/X, honours X_FILE
```

**`<NAME>_FILE` supplies the framework's own credentials.** `SecurityConfig` and
`StorageConfig` bind `SECRET_KEY`, `DB_PASSWORD` and the rest from the process
environment, not through `get_secret()`, so `SECRETS_BACKEND=file` alone leaves
them unset. Name the mounted file instead:

```bash
SECRET_KEY_FILE=/run/secrets/secret_key
DB_PASSWORD_FILE=/run/secrets/db_password
# also: ADMIN_PASS_FILE, ADMIN_PASS_HASHED_FILE, API_KEYS_{USER,ADMIN,JOB,SCOPED}_FILE,
#       JWT_SIGNING_KEY_FILE, JWT_KEYS_FILE, METRICS_PASSWORD_FILE, DATA_ENCRYPTION_KEYS_FILE
```

The plain variable wins when both are set (and a warning is logged); an empty one
counts as unset. The file is resolved through symlinks (Kubernetes mounts secrets
as a chain of them) and must be a regular file, not world-writable, at most 64
KiB; one trailing newline is removed. A file that cannot be used stops startup
with an error naming the setting and the path, never a fallback and never the
content. Credentials of other config classes (LLM provider keys, `SENTRY_DSN`)
do not read `_FILE` yet. Details:
[Security & Encryption](../core-modules/security.md).

```python
from baselith.core.security import get_secret

db_password = get_secret("DB_PASSWORD")   # SecretStr | None
```

External managers (HashiCorp Vault, cloud secret managers) ship as a package
that declares a provider under the `baselith.secrets_providers` entry point:
install it, set `SECRETS_BACKEND=vault`, done — no startup code. In-process
registration via `register_secrets_provider("vault", factory)` remains for
tests and embedding. An unknown, ambiguous or broken backend fails closed
instead of falling back to the environment. See
[Security & Encryption](../core-modules/security.md#external-backends-vault-cloud-secret-managers).

### Encryption at Rest

Protect PII columns and other sensitive values with authenticated AES-256-GCM
field encryption. Opt-in via `DATA_ENCRYPTION_KEYS`. Within the framework only
the Postgres webhook store uses it (endpoint secrets and headers); your own
columns are encrypted by calling the encryptor:

```python
from baselith.core.security import get_field_encryptor

enc = get_field_encryptor()               # None if not configured
if enc:
    token = enc.encrypt("user@example.com")
    plain = enc.decrypt(token)
```

`encrypt()` always encrypts — a value that merely starts with `enc:` is data, not
a token. Bind a value to where it lives with `context=` so a ciphertext copied
into another row or tenant fails instead of being served:

```python
from baselith.core.security import field_context

where = field_context(tenant_id, "users", "email", row_id)
token = enc.encrypt("user@example.com", context=where)     # enc:v2:...
enc.decrypt(token, context=where)
```

A passphrase key shorter than 32 characters is logged as an error in production
(naming the key id, never the value); prefer `openssl rand -base64 32`.

### Secret / Key Rotation

Encryption keys are **versioned**; a token embeds the id of the key that
produced it, so rotation is lossless:

1. Add the new key and make it active:
   `DATA_ENCRYPTION_KEYS=v1:<old>,v2:<new>`, `DATA_ENCRYPTION_ACTIVE_KEY_ID=v2`.
2. Old ciphertext keeps decrypting (the `v1` key stays loaded).
3. Re-encrypt lazily — `encryptor.needs_rotation(token)` flags ciphertext made
   by a non-active key, and `encryptor.rewrap(token)` moves it to the active one
   (carrying a `context=` over; `to_context=` rebinds it).
4. Drop the old key once nothing reports `needs_rotation`.

The same procedure retires a weak passphrase key: add a strong key under a new
id, make it active, `rewrap`, then remove the weak entry.

For `SECRET_KEY` / JWT signing rotation, roll the env value and force re-login
(short token TTLs minimise the window), or rotate through a `JWT_KEYS` ring and
then set `JWT_ACCEPT_LEGACY_SECRET_KEY=false` (the procedure is in
[Auth](../core-modules/auth.md#key-rotation-without-logging-everyone-out)). Full
details: [Security & Encryption](../core-modules/security.md).

---

## Rate Limiting

The distributed rate limiter uses Redis to count requests per identifier (role + user/key/IP). The counter is initialised with `SET NX EX` before being incremented with `INCR`, making the TTL-assignment atomic and eliminating the race condition that previously allowed unlimited requests under high concurrency.

Per-scope limits default to `RATE_LIMIT_USER_PER_MINUTE=60` and `RATE_LIMIT_ADMIN_PER_MINUTE=120` (admin is **no longer unlimited** by default — a `None` limit no-ops the limiter, which left admin endpoints unthrottled). `RATE_LIMIT_JOB_PER_MINUTE` remains unset (trusted server-to-server jobs) unless configured. Set any of these to a high value to widen a scope.

`RATE_LIMIT_FAIL_MODE` decides what happens when the Redis limiter backend is
unreachable. Left unset it resolves when the limiter is built: `closed` in
production **when a Redis cache backend is declared** (`CACHE_BACKEND=redis`) —
the per-role limits, the auth-failure throttle and the admin lockout are
brute-force and cost controls, and an outage of the shared counter must not
silently widen them to N× across replicas — and `open` everywhere else: outside
production, and in a deployment that never configured Redis, where the
per-process window is the design rather than a degraded state (the same rule
the A2A nonce ledger and the AP2 replay guard apply). Set `open` or `closed`
explicitly to pin either behaviour; `closed` answers `503` with `Retry-After`
for rate-limited routes while Redis is down.

**Anonymous traffic is metered too.** On deployments that opt out of
authentication (`AUTH_REQUIRED=false` with no API keys configured), requests
that pass the anonymous gate are still rate-limited per client address
(`default:anonymous:{client_bucket(ip)}` — IPv6 by its /64, like every other
IP-keyed control here) before reaching the route — disabling auth no
longer hands out unmetered LLM invocation to anyone who can reach the port.

**Failed authentication is throttled per source IP.** The per-scope limits above
only meter already-authenticated traffic, so a request with rejected credentials
never reaches them. To close the credential brute-force / stuffing vector,
rejected auth attempts are counted per client IP on a dedicated key
(`authfail:{ip}`) using `AUTH_FAILURE_LIMIT_PER_MINUTE` (default **20**, over the
same `RATE_LIMIT_WINDOW_SECONDS` window): once an IP exceeds the budget it gets
`429` (with `Retry-After`) instead of an unmetered stream of `401`s. Successful
auth never touches this counter, so a mistyped token or a NAT'd client is not
penalised. Set it to a blank value to disable the throttle (not recommended —
it leaves every authenticated route brute-forceable).

A failure is any *presented* credential that does not authenticate — whether
the auth layer raises or, as it does for an unknown bearer token or API key,
resolves the caller to the anonymous identity. A request that carries no
credential at all is not charged. IPv6 clients are bucketed by their **/64**
(one subscriber usually holds a whole /64, so keying on the full address
would hand an attacker 2^64 fresh budgets); IPv4-mapped IPv6 addresses count
as the embedded IPv4 address. The MCP endpoint charges the same bucket.

**Rejections that nothing meters do not write unbounded audit rows.** A request
with no credential is not charged to the failure window above, and a `403` is
rejected before the per-identity limiter, so with a durable audit sink
(`AUDIT_ENABLED`) each used to cost a transaction, an fsync and 180 days of
retention. Their audit rows now draw on a per-source budget on the same
limiter, one budget each for a request with no credential, a credential that did
not verify, and a `403`: the first `AUTH_FAILURE_LIMIT_PER_MINUTE` events per
client bucket (five times that per **credential** for a `403`, so one holder of
a shared-role API key cannot spend the others' budget) are recorded verbatim, the
rest are counted in `security_events_total{reason="audit_suppressed"}` and
written as one `AUTH_FAILED` summary row per window
(`action=unauthorized_suppressed` / `invalid_credential_suppressed` /
`forbidden_suppressed`, `details.suppressed` carrying the count). A ceiling of
ten times the per-source budget bounds the rows per outcome across all sources,
so a flood that rotates its address writes no more. The budget check never
moves `security_events_total{reason="rate_limited"}` (real throttling only), and
a Redis outage is logged once a minute for it, not once per request. The HTTP
response is unchanged. See
[Middleware › Audit rows are budgeted](../core-modules/middleware.md#audit-rows-are-budgeted).

The **in-process fallback** map used while Redis is down is capped at 10 000
keys, oldest evicted first, so an address-rotating client cannot grow it
without bound within one window.

A per-request **cost budget** breach (`BudgetExceededError` — token, graph- or
SQL-query limits) is rendered as a `429` RFC 9457 problem document
(`urn:baselith:error:budget_exceeded`) wherever it is raised: a dedicated
exception handler covers errors thrown deep inside application code, which
Starlette's `ExceptionMiddleware` would otherwise convert to a generic 500
before the cost-control middleware could see them.

---

## Admin Account Lockout {#admin-account-lockout}

After **5 failed** HTTP Basic Auth attempts within **60 seconds**, further attempts are locked out for **15 minutes**. The counter is keyed on the **client IP**, not the (guessable) admin username — so an attacker cannot lock the legitimate admin out by hammering the login. The counter is stored in Redis (in-memory fallback) and cleared on successful login. Each failure is recorded by a single atomic Lua script (increment, arm the window, extend to the lockout TTL at the threshold), so a crash mid-update can never leave a counter without an expiry — which used to mean a permanent lockout for that IP.

**A distributed guesser meets a global ceiling.** The lock above is per source,
so a guesser with many addresses gets a fresh budget from each. Every *failed*
admin Basic verification, from any source, is therefore also charged to one
shared window (Redis, so across replicas; per-process when Redis is down). When
that window holds more than **50** failures (the per-source threshold of 5
times 10, derived, not configured) the ceiling trips for one 60-second window.
While it is tripped:

- a source that **signed in as admin within the last 12 hours** is untouched. It
  keeps being verified under its own 5-failure lock, so the operator's console,
  polls and scrapes carry on through an attack;
- every other source gets the lockout's own `429` (`Account temporarily locked.
  Try again later.`) **before** its credential is looked at. The refusal costs
  nothing to give and reveals nothing about the guess: the right password gets
  the same answer as a wrong one, and it does not say which of the two locks
  fired.

Correct credentials are never charged, so they cannot trip it. This bounds the
distributed guesser's total rate to about 50 attempts a minute, down from "5
per address times the number of addresses". It does **not** protect a password
weak enough to fall within that rate (use `ADMIN_PASS_HASHED` and a long
secret), a guesser who shares an address with the operator (the per-source lock's
job), or the API-key and bearer-token paths, which never come through here. Its
price: while it is tripped, an operator signing in from an address that has
never succeeded before is told to try again after the window. The `/metrics`
scrape credential shares this check, so a scraper on an address that never
signed in as admin is refused too until the window passes. Trips are logged as
one `ERROR` and counted (`security_events_total{reason="admin_global_ceiling"}`;
each refusal as `admin_global_throttle`).

**A concurrent burst cannot race past the threshold.** Lockout check, PBKDF2
verification and failure accounting run as one sequence
(`authenticate_admin_basic`): each derivation takes one of a small per-process
pool of slots (`KDF_MAX_CONCURRENCY`, **2**), and the lockout is re-checked and
the failure recorded *inside* the slot. Before, 500 parallel requests from one
source all passed the up-front check while the counter was still below 5 —
500 guesses and 500 PBKDF2 derivations at 600k iterations, enough to saturate
every core. Now at most the threshold plus the slot count get a derivation. A
credential verified within the cache TTL skips the slot entirely, so a
legitimate burst (dashboard polls, metrics scrapes) never waits. Clients are
keyed by IPv4 address or IPv6 /64, as above. The in-memory fallback applies
the same 60-second failure window as the Redis key, restarts counting once a
lock has expired, and is bounded to 10 000 entries.

!!! warning "Behind a reverse proxy: run uvicorn with `--proxy-headers`"
    IP-keyed protections (this lockout, anonymous rate limiting) key on
    `request.client.host`. Behind a load balancer without `--proxy-headers`
    (plus `--forwarded-allow-ips` pinned to the proxy address) every client
    shares the LB's IP — 5 bad attempts from **anyone** would lock **every**
    admin out. `scripts/prod-preflight.sh` reminds you about this.

**PBKDF2 iteration floor.** When `ADMIN_PASS_HASHED` is used, hashes with
fewer than `PBKDF2_MIN_ITERATIONS` (**100 000**) iterations are rejected
outright (the log message shows how to regenerate) — a hand-rolled
`pbkdf2_sha256$1$…` value can no longer masquerade as a real KDF. Hashes
between the floor and `PBKDF2_RECOMMENDED_ITERATIONS` (**600 000**, OWASP's
current PBKDF2-SHA256 recommendation) still **verify but log a warning**
telling the operator to regenerate with ≥ 600 000 iterations at the next
rotation — a silently accepted 100k hash would stay under-hardened forever.

**Argon2id.** `ADMIN_PASS_HASHED` also accepts the standard Argon2id encoding
(`$argon2id$v=19$m=…,t=…,p=…$…`), OWASP's first choice for password storage.
Produce one with `argon2.PasswordHasher().hash(password)` (the defaults clear
the floor). A hash tuned below the OWASP minimum (`ARGON2_MIN_MEMORY_KIB`
**19 456**, `ARGON2_MIN_TIME_COST` **2**) is rejected outright, like a
low-iteration PBKDF2 value. Existing PBKDF2 hashes keep working unchanged;
the verified-credential cache and the KDF slot pool apply to both.

**TOTP step-up (MFA).** `TOTPProvider.verify_code(..., identity=...)` enforces
single-use codes (an accepted OTP cannot be replayed within the clock-skew
window, RFC 6238 §5.2) and throttles failed attempts per identity (RFC 4226
§7.3). With `CACHE_BACKEND=redis` the guard is shared by every worker (a code used
on one is refused on all, atomic `SET NX EX`), and the in-memory guard never evicts
an identity still inside its window under a flood. See
[MFA](../core-modules/mfa.md) for the pluggable guard. The signed workflow trigger
shares its replay memory the same way
([Inbound trigger](../core-modules/workflow-catalog.md#inbound-trigger)).

---

## CORS (Cross-Origin Resource Sharing)

The framework implements a strict CORS policy to prevent unauthorized cross-origin requests, especially for authenticated endpoints.

### Wildcard Origins vs Credentials

Following security best practices and the CORS specification, **credentials (cookies, Authorization headers, Basic Auth) cannot be used with a wildcard origin (`*`)**.

- **If `ALLOW_ORIGINS=["*"]`**: The framework automatically sets `allow_credentials=False`. This is safe for public APIs but will break the Admin Console and other authenticated cross-origin tools if accessed from a different origin.
- **If credentials are required**: You **MUST** explicitly list the allowed origins in `ALLOW_ORIGINS` (e.g., `["https://admin.myapp.com", "https://myapp.com"]`).
- **Startup guard**: configuring `*` together with admin credentials — `ADMIN_PASS` **or** `ADMIN_PASS_HASHED` — fails startup: the CSRF `Origin` comparison is a no-op under wildcard (only the [`Sec-Fetch-Site` fallback](#csrf-protection) still bites), while browsers replay cached Basic-auth credentials on cross-site form POSTs against the admin endpoints.

!!! critical "Security Footgun Prevented"
    Previous versions allowed `allow_credentials=True` with a regex-based wildcard bypass. This has been removed. The framework now enforces a hard-fail or credential disablement when `*` is used, protecting the Admin Console from CSRF-like data theft.

---

## CSRF Protection

`CSRFOriginMiddleware` (pure ASGI, `baselith/core/middleware/csrf.py`) validates the `Origin` header on all state-changing requests (`POST`, `PUT`, `DELETE`, `PATCH`).

1. **Origin Validation**: If an `Origin` header is present, it must match one of the entries in `ALLOW_ORIGINS` — **or** the request must be same-origin: `Sec-Fetch-Site: same-origin`, or an `Origin` whose scheme, host and port equal the request's own (scheme + `Host` header; the fallback for browsers without Fetch metadata). A page served by the deployment itself — the `/admin` dashboard — therefore needs no `ALLOW_ORIGINS` entry. A *sibling* host (`Sec-Fetch-Site: same-site` with a foreign `Origin`) is **not** implicitly trusted: `same-site` also covers subdomains the operator may not control (user-content hosts, third-party-hosted subdomains), so split `api.`/`app.` deployments list the app origin in `ALLOW_ORIGINS`. Pin `TRUSTED_HOSTS` in production so the `Host` the comparison reads is one you serve.
2. **Wildcard Handle**: If `ALLOW_ORIGINS` contains `*`, the origin check is relaxed for public endpoints, but credentials remain disabled (see [CORS](#cors-cross-origin-resource-sharing)) and the Fetch-metadata fallback below still applies.
3. **Fetch-metadata fallback**: A request with **no** `Origin` but `Sec-Fetch-Site: cross-site` is rejected — **including in wildcard mode**. The header is set by the user agent and cannot be forged from script, so its presence is positive proof that a *browser* initiated the request from another site. This closes the two gaps the `Origin` check alone leaves open: cross-site requests that reach the server without an `Origin` (origin-stripping intermediaries, some legacy form posts) and the wildcard no-op.
4. **No-Origin Requests**: Requests with **neither** header (direct `curl` calls, server-to-server SDKs) are permitted, as no browser can produce that combination. Without an `Origin`, `Sec-Fetch-Site: same-origin`, `same-site` and `none` are likewise permitted; with an `Origin` present, rule 1 decides.

Bearer-token and API-key authentication are inherently immune to CSRF because they require an explicit header that browsers won't add automatically to cross-origin requests.

Rejections answer `HTTP 403` with `{"detail": "CSRF check failed: origin not allowed."}` and increment `security_events_total{reason="csrf_origin_rejected"}`.

---

## WebSocket Origin Validation (CSWSH)

The Same-Origin Policy **does not apply to WebSockets**. Any page on the internet
can call `new WebSocket("wss://your-host/...")`, and the browser attaches the
ambient cookies / Basic-Auth credentials to the handshake — the socket comes up
authenticated as the victim. This is Cross-Site WebSocket Hijacking, and an
`Origin` check on the handshake is the only thing that stops it.

The same `CSRFOriginMiddleware` therefore also runs on `websocket` scopes,
applying the **identical** decision function against `ALLOW_ORIGINS`:

- Handshake with an `Origin` that is not allowlisted and not the deployment's own origin ⇒ rejected.
- Handshake with no `Origin` but `Sec-Fetch-Site: cross-site` ⇒ rejected.
- Handshake with no `Origin` at all ⇒ allowed (native/CLI WebSocket clients).
- Every handshake is checked: a WebSocket has no "safe method" equivalent, it is
  bidirectional from the first frame.

!!! note "Same-origin UIs need no entry"
    Browsers send `Origin` on same-origin WebSocket handshakes too. A browser UI
    served from the same deployment (e.g. a plugin dashboard that opens a
    WebSocket) is admitted when that `Origin` equals the handshake's own origin
    (`ws`→`http`, `wss`→`https`, host and port from the `Host` header). Behind a
    TLS-terminating proxy that does not forward the scheme, the server sees
    `ws`/`http` while the page is `https`: list the public origin in
    `ALLOW_ORIGINS` (or enable proxy-header handling) in that case.

**How the handshake is denied at the ASGI level.** Returning without answering
would leave the peer hanging until it times out, so the middleware always emits
a response:

| Server capability | Denial emitted | What the client sees |
| --- | --- | --- |
| `websocket.http.response` in `scope["extensions"]` (uvicorn `websockets` and `wsproto` impls, Starlette `TestClient`) | `websocket.http.response.start` + `.body` | Real `HTTP 403` with a JSON body, visible in devtools and access logs |
| Extension unavailable | `websocket.close` sent **before** `websocket.accept`, code `1008` (policy violation) | Failed handshake (uvicorn answers `HTTP 403`) |

The initial `websocket.connect` message is consumed first, keeping the exchange a
well-formed ASGI conversation. Rejections increment
`security_events_total{reason="cswsh_handshake_rejected"}`.

`SecurityHeadersMiddleware` and `RequestSizeLimitMiddleware` still pass
`websocket` scopes through unchanged — a handshake has no HTTP response to
decorate and no `http.request` body to meter.

---

## Host Header Validation

`TrustedHostMiddleware` is mounted **only** when `TRUSTED_HOSTS` is non-empty,
and the default is an empty list — so out of the box nothing validates the
`Host` / `X-Forwarded-Host` header. Whoever can reach the app then chooses the
hostname it believes it is served from, which poisons every absolute URL built
from the request (password-reset and verification links) and any cache keyed by
host.

Recommended production setup:

- Set `TRUSTED_HOSTS` to the public domains actually served by your reverse proxy.
- Keep `localhost` only if you really expose local health checks through that host.
- Do not use `*` in production unless you intentionally want to disable host validation.

Example:

```env
TRUSTED_HOSTS=["api.example.com","admin.example.com"]
```

`.env.example` ships `TRUSTED_HOSTS=["localhost","127.0.0.1"]` so a local copy
of the template works out of the box (any other `Host` gets **400**). A
production boot whose allowlist holds **only** loopback names logs a WARNING —
the template value carried over unedited would answer 400 to the public
hostname. Starlette compares the `Host` up to the first `:`, so the port is
ignored and an IPv6 literal (`[::1]`) can never match.

!!! danger "Startup check: empty `TRUSTED_HOSTS` in production is fail-closed"
    `baselith.core.api.startup_checks._warn_missing_trusted_hosts` — run from
    `warm_auth_singletons()` during lifespan — **refuses to start** the app in
    production when `TRUSTED_HOSTS` is empty (`UnvalidatedHostConfigError`,
    with remediation in the message), the same posture as the JWT trust
    perimeter. A deployment that consciously accepts the risk — a proxy that
    already rewrites `Host`, an internal-only service — opts out with
    `BASELITH_ALLOW_UNVALIDATED_HOST=true`, an auditable escape hatch that
    downgrades the check to an ERROR log. Outside production it is silent.

<!-- markdownlint-disable MD046 -->
<!-- The admonitions below have more than one paragraph, so their continuation is
     indented by four spaces; markdownlint reads that as an indented code
     block. -->

!!! danger "Startup check: an RLS policy that applies to nobody is fail-closed"
    `baselith.core.db.rls_posture.enforce_rls_posture` — run from
    `run_startup_health_checks()` — **refuses to start** the app in production
    when `DB_RLS_ENABLED=true` and the role the pool authenticates as defeats
    the policies (`RlsBypassError`). PostgreSQL skips a policy for a
    `SUPERUSER`, for a `BYPASSRLS` role, and for the **table owner** without
    `FORCE ROW LEVEL SECURITY` — and the default `DB_USER` is the owner, so the
    misconfiguration looks identical to a working one from the application
    side. The escape hatch is `BASELITH_ALLOW_RLS_BYPASS=true`; the remedy is a
    least-privilege role, provisioned by `database.runtimeRole` (Helm) or
    `compose.rls.yaml` — see
    [Multi-Tenancy](multi-tenancy.md#defense-in-depth-row-level-security). With
    `DB_RLS_ENABLED` off the check is a no-op. The same check refuses, **in
    every environment**, `DB_RLS_ENABLED=true`
    together with `DB_PREPARED_STATEMENTS=false` — the setting that declares a
    transaction-mode pooler, which does not preserve the session-scoped
    `app.tenant_id` between statements — unless `DB_RLS_TENANT_SCOPE=transaction`,
    which binds the tenant inside the transaction the pooler pins to one
    backend. `BASELITH_ALLOW_RLS_BYPASS` does not cover it. The pool factory refuses the same combination, so the CLI, the
    task-queue worker and migration Jobs cannot open a pool with it either.

    Two things sit beside the refusal and **never refuse a boot themselves**.
    The probe also lists tenant tables no policy covers (a plugin store without
    one, an owned table without `FORCE`) and the pgvector `vs_<collection>`
    tables, which hold the tenant only in a JSONB payload — logged at `ERROR` in
    production, `WARNING` elsewhere. And a check that **could not run** (database
    down at boot) leaves a production pod *unverified*: the first working
    checkout re-probes, and `GET /health/ready` answers `503` until a probe finds
    the posture sound. See [Database](../core-modules/db.md#what-else-the-posture-reports).

!!! info "Audit trail: truncation is detected, within stated limits"
    `verify_chain()` used to anchor on the first surviving record, so deleting the
    newest records, or the whole table, still verified. A keyed **checkpoint** in a
    second file beside the database (`<AUDIT_DB_PATH>.checkpoint`, mode `0600`) now
    records the record count, the oldest and newest sequence numbers and the head
    hash, and verification fails with `truncated: true` and both sets of numbers
    when the chain is shorter. It protects against casual truncation and a restored
    backup, **not** against an attacker who can write both files and holds the key
    (or, with no `AUDIT_CHAIN_HMAC_KEY`, who needs none). A crash between the chain's
    commit and the checkpoint's is not truncation and heals on the next write: a chain
    ahead of its checkpoint is accepted only while the recorded head is still in place,
    and a purge that lost its checkpoint update is told from deleted oldest records by
    an authenticated receipt the purge writes with its `DELETE`. The compliance profiles
    report a missing `AUDIT_CHAIN_HMAC_KEY` whenever auditing is on. See
    [Audit trail](../core-modules/audit-trail.md#truncation-and-the-checkpoint).

!!! info "Erasure reaches run state, within stated limits"
    Subject erasure covers `interactions`/`feedback`, the consent log and now the
    **durable run state** (checkpoints, their history, the tool-call ledger of those
    runs). It does not reach a run that recorded no user identity, a ledger row
    whose run is already gone, or the chat-history cache. The tenant purge reports
    in its result which stores it did not read. Exactly which, and why:
    [Privacy › Erasure coverage](../core-modules/privacy.md#erasure-coverage).

<!-- markdownlint-enable MD046 -->

---

## Security Headers

Four baseline headers are emitted on **every response**, regardless of configuration:

| Header                    | Value                  |
| ------------------------- | ---------------------- |
| `X-Content-Type-Options`  | `nosniff`              |
| `X-Frame-Options`         | `DENY` (configurable)  |
| `Referrer-Policy`         | `same-origin`          |
| `X-XSS-Protection`        | `0` (disabled)         |

!!! note "`X-XSS-Protection: 0`"
    The legacy XSS auditor header is deprecated: modern browsers ignore it and
    `1; mode=block` could itself introduce a side channel in older ones. Per
    current OWASP guidance it is set to `0` and protection relies on the CSP.

`Content-Security-Policy` ships a strict default (operator value via
`CONTENT_SECURITY_POLICY` always wins) whose `connect-src` contains **no bare
`ws:`/`wss:` sources** — a scheme-only source matches *every* host, which
would hand an XSS foothold a free WebSocket exfiltration channel. CSP3
browsers already allow same-origin sockets under `'self'`; deployments needing
cross-origin sockets set the policy explicitly. Its `img-src` accepts
`'self' data: blob: https:` — `blob:` is there because a bundled SPA that
fetches an image over the authenticated API can only render it through
`URL.createObjectURL`, and a `blob:` URL is minted by the page from bytes it
already holds, so it opens no exfiltration path of its own. The default policy
also states `base-uri 'self'`, `form-action 'self'` and `object-src 'none'` —
all three are *permissive* when omitted, and leaving them unset would let a
`<base>` injection rebase every relative script URL, an injected form post
credentials to a foreign origin, and legacy plugin embedding stay open. `Permissions-Policy` ships a **restrictive default** — it denies `geolocation`, `camera`, `payment`, `usb`, and the motion sensors, and allows `microphone` for the page's own origin only (`microphone=(self)`, needed for browser voice input; embedded frames still cannot request it; `getUserMedia` also needs HTTPS or localhost) — and is emitted by default; override it via `PERMISSIONS_POLICY`, or set it empty to omit the header. `Strict-Transport-Security` is **enabled by default** (`ENABLE_HSTS=true`) and requires TLS termination upstream — set `ENABLE_HSTS=false` only in environments without TLS. The cross-origin isolation pair from the OWASP Secure Headers Project ships too: `Cross-Origin-Opener-Policy: same-origin-allow-popups` (`CROSS_ORIGIN_OPENER_POLICY`) and `Cross-Origin-Resource-Policy: same-origin` (`CROSS_ORIGIN_RESOURCE_POLICY`) — set either empty to omit it, or `same-site` on CORP for a split api/app subdomain layout. All are emitted only when `SECURITY_HEADERS_ENABLED=true`. Independently of that switch, a response to a **credentialed** request (`Authorization` / `X-API-Key` present) gets `Cache-Control: no-store` unless the route set its own directive, so an authenticated payload never lands in a shared or browser cache.

`SecurityHeadersMiddleware` is implemented as pure ASGI — `BaseHTTPMiddleware` is **forbidden** by the architecture rules because it wraps every request in an extra anyio task and breaks streaming/cancellation semantics. Any new HTTP middleware **must** follow the same pattern.

---

## Request Body Size Limit

`RequestSizeLimitMiddleware` (pure ASGI, registered immediately after the request-id middleware) protects the application from memory-exhaustion DoS via oversized POST/PUT bodies. Enforcement is two-stage:

1. **Fast reject** when the `Content-Length` header exceeds `MAX_REQUEST_SIZE_BYTES` (no body read).
2. **Streaming counter** on the receive channel that cuts the request off the moment the cumulative body size crosses the cap — defends against chunked-encoding bypass and missing `Content-Length`. The over-cap chunk never reaches the handler (the receive channel raises, so `request.body()` cannot buffer the remainder first), and a handler that swallows that exception still has its response replaced by the `413` (or cut short, if it had already started responding).

Rejected requests receive `HTTP 413 Request Entity Too Large` with `Connection: close` (the unread body is never drained for keep-alive) and increment the Prometheus counter `security_events_total{reason="request_too_large"}`. WebSocket and lifespan scopes are passed through unchanged. Set `MAX_REQUEST_SIZE_BYTES=0` to disable the check (not recommended outside dev).

For large file uploads beyond ~100 MiB, prefer a dedicated streaming-upload endpoint that pipes directly to object storage rather than raising the global cap.

---

## SSRF Protection

The scraper validates all outgoing URLs against a private-IP blocklist. Hostname resolution happens at validation time and the HTTP client connects directly to the **verified IP** (IP pinning), preventing DNS rebinding attacks where a second resolution at connection time could return a private address.

```python
# Internal helper — used automatically by HttpxFetcher
from baselith.core.scraper.utils import get_pinned_url_for_host

result = get_pinned_url_for_host("https://example.com/page")
if result is None:
    raise ValueError("SSRF check failed")
pinned_url, original_host = result
# HTTP client connects to the pinned IP; Host header preserved
```

The Playwright fetcher additionally routes **every** request the rendered
page issues — not just the initial navigation — through the same guard, so a
scraped page cannot smuggle an SSRF probe through a same-origin
`<img>`/`fetch` sub-resource load. See [Web Scraper §Security &
SSRF Protection](../core-modules/scraper.md#security-ssrf-protection).

!!! note "Canonical location"
    `baselith.core.scraper.utils` is a compatibility shim that re-exports from the canonical
    module `baselith.plugins.web_scraper.utils`, whose SSRF checks now delegate to the
    unified `baselith.core.security.ssrf` module (see [Security & Encryption
    §SSRF Protection](../core-modules/security.md#ssrf-protection)). New code
    should import from `baselith.plugins.web_scraper.utils` or `baselith.core.security.ssrf`
    directly.

---

## OWASP Top 10 Mitigations

The framework provides protections for main OWASP vulnerabilities:

| #       | Vulnerability             | Mitigation                                                                              |
| ------- | ------------------------- | --------------------------------------------------------------------------------------- |
| **A01** | Broken Access Control     | RBAC, tenant isolation, route protection, plugin API requires `admin` role              |
| **A02** | Cryptographic Failures    | TLS 1.3, PBKDF2-SHA256 for admin passwords, secrets via `SecretStr`                    |
| **A03** | Injection                 | Input validation, parametrized queries, path traversal protection on file ingest        |
| **A04** | Insecure Design           | Security by design, CSRF middleware, atomic rate limiter, request body size limit         |
| **A05** | Security Misconfiguration | Secure defaults, startup validation, baseline security headers always active, pure-ASGI middleware only (no `BaseHTTPMiddleware`) |
| **A06** | Vulnerable Components     | Updated dependencies, `pip-audit` CVE scan in CI, Bandit static analysis; JSON used for all cache serialization |
| **A07** | Auth Failures             | Atomic rate limiting, per-IP failed-auth throttle, admin account lockout (5 attempts / 15 min lock) plus a global failure ceiling, platform-tenant gate on deployment-wide routes |
| **A08** | Software Integrity        | Signed packages, checksum verification                                                  |
| **A09** | Logging Failures          | Structured audit logging; plugin management actions fully audited                       |
| **A10** | SSRF                      | URL validation, DNS resolution at validation time, IP pinning to prevent DNS rebinding  |

---

## Security Audit Logging

Security events go through the audit logger (`baselith/core/observability/audit.py`),
not the application logger. `get_audit_logger()` returns the process-wide
`AuditLogger`, which fans each `AuditEvent` out to its sinks — a
`LoggerAuditSink` by default; add the hash-chained `SQLiteAuditSink`
(`baselith/core/observability/audit_chain.py`) with `add_sink(...)` when the trail has
to be evidence rather than telemetry.

The logger sink writes each event as structured log fields under the message
`audit_event` (`event_id`, `event_type`, `user_id`, `tenant_id`, `session_id`,
`resource`, `action`, `details`, `success`, `ip_address`, and `event_timestamp` for
the event's own instant), not as one pre-rendered JSON string; a field that holds
`None` or `""` is not rewritten to `[REDACTED]`.

```python
from baselith.core.observability import AuditEventType, audit_emit, get_audit_logger

audit = get_audit_logger()

# Authentication outcome: AUTH_LOGIN on success, AUTH_FAILED otherwise
await audit.log_auth(
    success=False,
    user_id="user-123",
    ip_address=request.client.host,
    user_agent=request.headers.get("user-agent"),  # extra kwargs land in details
)

# Administrative action
await audit.log(
    AuditEventType.ADMIN_ACTION,
    user_id=admin.user_id,
    tenant_id=admin.tenant_id,
    resource=f"user:{deleted_user_id}",
    action="user_deletion",
    ip_address=request.client.host,
)

# From synchronous code: scheduled fire-and-forget on the running loop
audit_emit(AuditEventType.CONFIG_CHANGE, user_id=admin.user_id, action="rotate_keys")
```

`log_api_request(method, path, ...)` and `log_chat(query, ...)` are the other
convenience wrappers; the framework itself already emits `AUTH_FAILED` when a
protected route is reached without a valid identity (`enforce_auth`),
`TOOL_START`/`TOOL_INVOKE`/`TOOL_BLOCKED` from the orchestration enforcement chokepoint,
`TOOL_HOOK_GRANT` (a system event, `user_id="system"` and no tenant) when a
tool-hook registry resolves whether a plugin's hooks may read argument and
result views and when that answer changes, and
the `PRIVACY_*` and `INCIDENT_*` families from their subsystems. A sink that
raises never breaks the request path — the error is logged and the remaining
sinks still receive the event.

---

## Security Checklist

Before go-live, verify every point:

### Authentication Verification

- [x] JWT secret key is at least 256 bits long
- [x] No credential is still a template placeholder (`__CHANGE_ME__`): production refuses to start with one in `SECRET_KEY`, `API_KEYS_*`, `ADMIN_PASS*`, `METRICS_PASSWORD`, `JWT_KEYS`, `JWT_SIGNING_KEY` or `DATA_ENCRYPTION_KEYS`
- [x] Tokens have reasonable expiration (1-24h)
- [x] Refresh token implemented for long sessions
- [x] Failed-auth throttle per source IP left on (`AUTH_FAILURE_LIMIT_PER_MINUTE=20`)
- [x] Admin Basic-auth lockout after 5 failed attempts in 60 s (15 min lock)
- [x] Admin Basic-auth failures are also capped across all sources (50 a minute); in production a plaintext `ADMIN_PASS` under 16 characters is refused unless `ADMIN_PASS_HASHED` is set
- [x] Deployment-wide surfaces (plugin management, Backstage export, indexing, `/status`) refuse a credential bound to a tenant other than `PLATFORM_TENANT_ID`
- [x] `APP_BASE_URL` set, so `JWT_ISSUER`/`JWT_AUDIENCE` bind tokens to this deployment
- [x] `JWT_STRICT_VALIDATION` on (automatic when `AUTH_REQUIRED=true` and both claims resolve)
- [x] `JWT_KEYS` + `JWT_ACTIVE_KID` configured, so the signing key can be rotated without ending every session; once the pre-ring tokens have expired, `JWT_ACCEPT_LEGACY_SECRET_KEY=false` so `SECRET_KEY` is no longer a permanent verification key
- [x] Refresh tokens are issued with `issue_refresh_token` (epoch-stamped) and a lineage cap is in force (`JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS`, default 30)
- [x] With OIDC on: `CACHE_BACKEND=redis` so federated revocations are shared, an `https` issuer, and `OIDC_TENANT_CLAIM` set whenever the provider issues one

### Network

- [x] HTTPS mandatory in production
- [x] CORS configured only for authorized domains
- [x] HTTP security headers configured (CSP, HSTS, etc.)
- [x] CSRF origin validation active for state-changing endpoints
- [x] WebSocket handshakes origin-validated against `ALLOW_ORIGINS` (anti-CSWSH)

### Input/Output

- [x] All inputs validated with Pydantic
- [x] Guardrails active for LLM inputs
- [x] Output encoding to prevent XSS

### Secrets

- [x] No hardcoded secrets in code
- [x] `.env` in `.gitignore`
- [x] Secrets manager in production (Vault, AWS SM) — `SECRETS_BACKEND=file` or an installed/registered backend supplies *connector* credentials; the framework's own (`SECRET_KEY`, `DB_PASSWORD`, `API_KEYS_*`, ...) come from the environment or `<NAME>_FILE`
- [x] Encryption at rest for PII/sensitive fields (`DATA_ENCRYPTION_KEYS`; the framework encrypts only webhook secrets itself — your columns call the encryptor)
- [x] Documented key-rotation procedure

---

## Runtime hardening controls

These framework-level controls are on by default; the notes below cover the
knobs and the production posture to verify.

### What counts as production

Most of the controls on this page are *conditional on the runtime environment*:
plugin signature enforcement, unsigned-A2A rejection, the A2A SSRF internal-host
deny, admin lockout on Redis loss, the JWT `iss`/`aud` startup check and the
anonymous `/docs` gate all ask `is_production_env()` first. That answer now has
exactly one implementation — `baselith/core/utils/runtime_env.py`, stdlib-only so the
plugin-integrity and A2A paths can share it — instead of the three
near-identical copies that previously drifted.

- **Production aliases are normalized.** `APP_ENV`/`ENVIRONMENT` set to
  `production`, `prod`, `prd` or `live` all resolve to `production`. Previously
  only the literal `production` counted, so `APP_ENV=prod` — the most common
  spelling in the wild — silently ran a production deployment with every
  control above disabled.
- **Unknown names fail closed.** A value outside both the production aliases
  and the known non-production list (`development`/`dev`/`local`, `test`/`ci`,
  `staging`/`stage`/`qa`/`uat`, `sandbox`/`demo`/`preview`, `preprod`/`nonprod`
  and their variants) is treated as production.
- **Undeclared environments harden when the config smells like prod.** When
  `AUTH_REQUIRED` is on but neither `APP_ENV` nor `ENVIRONMENT` was declared,
  `create_app()` arms `assume_production_when_undeclared()`
  (`baselith.core.utils.runtime_env`) and logs a startup warning: `is_production_env()`
  then answers `True`, so *every* gate above fails closed — plugin signature
  enforcement, unsigned-A2A rejection, the A2A SSRF internal-host deny, `/docs`
  off. Previously only `/docs` applied this heuristic while everything else
  silently relaxed to the `development` default. Declaring a known
  non-production name (`APP_ENV=development`, `staging`, `test`, …) opts out; a
  declared environment always wins over the assumed posture.

!!! warning "Upgrade check: custom environment names now harden"
    A deployment naming its environment something the framework cannot classify
    — `integration-eu`, `eu-west-1`, a typo — is newly treated as production and
    will refuse unsigned plugins, reject unsigned A2A traffic, deny internal A2A
    endpoints, hide `/docs`, and (with `AUTH_REQUIRED=true` and no
    `BASELITH_ALLOW_UNBOUND_JWT` opt-out) refuse to boot until `JWT_ISSUER` and
    `JWT_AUDIENCE` resolve. Declare a known non-production name in `APP_ENV` and carry
    the custom label in `DEPLOYMENT_ENVIRONMENT` instead. The full alias table
    is in [Configuration › Runtime
    environment](../core-modules/config.md#runtime-environment).

### Agentic loop enforcement

The orchestration safety primitives are enforced on the hot path, not merely
declared. `baselith.core.orchestration.enforcement` exposes two chokepoint helpers that
handlers call around each loop step and tool invocation:

- `enforce_iteration(context)` — advances the per-request `LoopBudget` (iteration
  cap) and raises `BudgetExceededError` at the limit.
- `enforce_tool_invocation(context, tool, category, cost_usd=..., args=...,
  accepts_rewrite=False)` — fail-closed order: **contract**
  (`ContractValidator.check_tool_call`) → **plugin capability**
  (`permissions.tools`) → **pre-hooks** (a tool hook can refuse the call,
  require approval or have PII masked in the arguments) → **redaction** of the
  arguments → **approval** (`enforce_approval`, when the autonomy matrix or a
  hook requires it) → **budget** (tool-call + USD cap) → **rate limit** →
  **audit**.

Pre-hooks run before the approval gate, so a policy decides before a person
is asked and the reviewer approves the arguments that will run. An obligation
the core cannot apply (a redaction path that matches nothing, a value it
cannot inspect) refuses the call; it is never passed over.

Two properties of the redaction pass matter when the data is hidden on
purpose. The view a hook reads is normalised (NFKC, invisible characters
dropped) and the real arguments are not, so an IBAN written with a zero-width
space or in fullwidth letters is found on the view. The pass therefore matches
the normalised form of each selected string as well, and when a requested kind
matches only there it replaces the **whole** string with `[KIND_REDACTED]`,
losing the surrounding text rather than leaving a fragment. And a hook that
detected the data on its view can return `RedactArgs(..., require_match=True)`:
if the pass then masks nothing of that obligation's kinds in the real
arguments, the call is refused instead of running unmasked while the hook's
records say "redacted". See
[Orchestration › Redaction is an obligation the core applies](../core-modules/orchestration.md#redaction-is-an-obligation-the-core-applies).

A tool hook sees the arguments only as a masked, bounded view, and only when
its plugin is a system plugin that declares `permissions.tool_hooks: [args]`,
verifies against its content hash in strict mode, and was granted
`tool_hooks.args` by the operator in `configs/plugins.yaml`. Three things an
operator should know about that view:

- **It is masked for credentials, not for personal data.** An IBAN, a card
  number or a phone number in an argument is readable by a granted hook;
  only e-mail local parts are cut. The masking recognises shapes, so a
  secret in free prose or inside base64 is not caught either.
- **A content hash is not a publisher identity.** Anyone who can edit the
  plugin directory can compute the hash again. With no
  [trust store](#plugin-trust-store) configured, the operator's `grants:`
  entry is the real gate. With trust roots, a trust store or
  `BASELITH_REQUIRE_PLUGIN_SIGNATURES=true`, the manifest must also carry a
  trusted Ed25519 signature.
- **The grant is not containment.** A plugin runs in the host process, and
  no in-process check contains it. The grant holds the framework's own path
  to the declaration and leaves an audit record.

See
[Orchestration › Tool hooks](../core-modules/orchestration.md#tool-hooks-hookspy).

The whole order applies to parallel tool calls too. Each helper is a no-op when
its primitive is absent, so custom handlers can call them unconditionally.
Defaults: 25 iterations, 50 tool calls, $0.50 per request.

**What the chokepoint covers.** Every tool call the framework makes, whoever asked
for it: the typed `Agent`, the ReAct loop, `ParallelToolExecutor`, the swarm
handler's sub-tasks, the sandboxed code a Tree-of-Thoughts thought runs, workflow
`TOOL`, `HTTP` and `CODE` nodes, inbound MCP `tools/call` and each action the
model chooses in a browser task. So a hook that forbids a tool forbids it from
each of them, and each call leaves one
[audit record with its outcome](../core-modules/audit-trail.md#tool-invocations-toolinvoke-toolblocked).
A test pins that set by call site and another runs each of them. Approval of a
workflow's `HTTP` writes and `CODE` nodes stays opt-in
(`WORKFLOWS_AUTONOMY_LEVEL`), and the single actions of a browser task are not
held for approval: the task is, as a whole.

A runtime started inside a request (an agent, a parallel executor, a workflow, a
browser task) takes the request's tool contract and hooks unless it carries its
own. A typed `Agent` a plugin
handler builds inside a request is gated by that request's own policy, approval
channel and checkpoint, for the tools whose category an author declared (a plain
callable left at the default category keeps running, and is logged once; a
plugin that passes its own `autonomy_policy`, or `None`, governs itself).

A plugin that runs a loop of its own, with its own tool list, is outside all of
this until it sends its calls through `governed_call`. Treat such a loop as
outside the controls described here; see [What is not gated](../architecture/agentic-patterns.md#what-is-not-gated).

**What a failed tool says is data.** The text a tool raises or returns about its
own failure (an HTTP tool may put the remote response body in its exception)
reaches the model bounded to 300 characters, scanned for indirect injection and
sealed in the untrusted envelope; the `Error` prefix and the tool name stay
outside. **A redaction a pre-hook asked for is stored, not only applied:** the
checkpoint step and the trajectory hold the masked arguments, while the step key
and the approval digest keep deriving from the real ones.

**Naming the calls of a host's own loop.** A host that drives its own tool
loop without a checkpoint can label its calls for the tool hooks with
`hook_run_scope(run_id=..., agent_id=...)`. The values reach the hook events,
and the run id the audit records, and nothing that decides: not an
idempotency-ledger key, a checkpoint or an approval request, and an id the call already carries wins over them.
They are labels the host chose, not an authenticated identity. A typed `Agent`
or ReAct run that nothing names (no checkpoint, no `run_id`, no host scope)
labels its own hook events with a generated run id, one per run, and the
agent's `name` as agent id when nothing else names it; that label has the same
limits, and a host's scope or a checkpoint id always wins over it. See
[Orchestration › Naming the calls of a host that owns its tool loop](../core-modules/orchestration.md#hook-run-scope).

**Tool lists of external MCP servers.** A tool's description is text the server
wrote and the model reads as an instruction, so a tool a policy has
quarantined has to be withheld before it is registered, not refused at call
time. `register_tool_list_reviewer` adds a process-wide reviewer that runs on
every `MCPClient.list_tools()`. The core ships no reviewer. A reviewer that
raises, answers with the wrong type or runs past
`MCP_TOOL_REVIEW_TIMEOUT_SECONDS` (default `2.0`) withholds the server's whole
listing, unless it was registered with `fail_closed=False`. With a reviewer
registered, a tool name listed more than once is withheld, every copy, before
any reviewer runs: a reviewer allows by name, so an approved tool listed next
to a different tool of the same name would otherwise pass as one. Names compare
case-sensitively. The server a reviewer sees is named by an identity that
carries no credential: no user info, query or fragment, and a path in which a
segment survives only when it is empty, a plain word (a letter, then up to 14
letters, `_` or `-`) or a short version or number (`v1`, `2`, `1.0`). Every
other segment, which is where a capability URL keeps its secret, becomes a
digest (`<h:`, the first 16 hex digits of its SHA-256 and `>`): the rule lists
what is safe rather than what a secret looks like, because a list of secret
shapes always misses one. The MCP client logs that identity (`server=`) and
never the URL. The review applies to listings: it does not recall a tool
already registered, and `call_tool()` does not consult it. See
[MCP › Reviewing a server's tool list](../core-modules/mcp.md#tool-list-review).

**Listing approvals.** `list_pending_approvals` returns the runs waiting for a
reviewer without the person's prompt. Called without a tenant it reads across
tenants as the system tenant, so only a surface entitled to every tenant may
call it that way. See
[Orchestration › Listing the pending approvals](../core-modules/orchestration.md#listing-the-pending-approvals-list_pending_approvals).

**Recording a decision against the request that was shown.** By default
`record_approval_decision` writes into whatever the run has pending and replaces
an earlier decision, so a stale tab or a second click can approve a later,
different call. Passing `expected_tool` and `expected_digest` (what
`PendingApproval` carries) makes the decision apply only to that request, and
`allow_overwrite=False` refuses a request that already holds an answer.
`reason_out` collects why nothing was recorded (`no_pending`, `mismatch` or
`already_decided`). The check and the write are one compare-and-set on the
checkpoint version, retried on a conflict, so two concurrent decisions cannot
both be recorded when overwriting is off. The function's defaults keep the
earlier behaviour. See
[Orchestration › Binding a decision to the request the reviewer saw](../core-modules/orchestration.md#binding-a-decision).

The `POST /approvals/{run_id}/decision` route always refuses to overwrite and
takes the listing's `tool_name` and `args_digest` as optional body fields: a
decision that names a request the run no longer holds answers `409`
(`approval_mismatch`) and records nothing, a second decision on one request
answers `409` (`approval_already_decided`), and omitting both fields is
deprecated (the response says `"bound": false`). Every reviewer of that router
authenticates with the one admin credential, so the record says an
administrator decided, not which person; per-person attribution needs
per-person authentication in front of the router. See
[REST API › approvals](../api/rest.md).

**What the reviewer is shown of the arguments.** A decision is bound to the
digest of the whole arguments, so the preview is built to be read and to say
when it is not complete: strings are masked one by one, by the name they sit
under (never over serialised JSON, which blanked a field named `code`), a
string under a credential name (`password`, `api_key`, and also `key`, `pin`,
`otp`, `totp`, `sig`, `signature`, `session`, `session_id`, `sid`) is blanked
whatever it holds and a mapping or list under one is blanked whole, only a
field named exactly `code` is shown unless its value looks like a credential
(so the source a reviewer is asked to let run stays readable), a bare number is
shown, a long field keeps its head and tail with
`[N of M chars omitted]` between them, and a synchronous approval channel gets
the same preview and the digest in its request `context`. See
[Orchestration › What the reviewer reads of the arguments](../core-modules/orchestration.md#approval-preview).

### SSRF: connection pinning

Outbound fetch guards resolve DNS and **pin the connection to the validated IP**
so the address checked is the address connected to (defeats DNS rebinding):

- **Webhooks** — `resolve_pinned_target()` returns a `(pinned_url, host)` pair;
  the dispatcher POSTs to the pinned IP with `Host` + TLS `sni_hostname` set to
  the original hostname, and `follow_redirects=False` so a 3xx cannot redirect
  to an internal host. Override for local dev only with `WEBHOOK_ALLOW_INTERNAL`.
- **BrowserAgent** — a Playwright route interceptor re-validates **every**
  request the page issues, not just navigation: sub-resource loads (scripts,
  images, fetch/XHR) and server-driven redirects are all checked, so a page
  cannot smuggle an SSRF probe through a same-origin asset request. DNS
  resolution runs off-loop and fails closed; decimal/octal/hex and
  IPv4-mapped-IPv6 encodings are normalized/blocked. A per-host verdict cache
  avoids a DNS lookup per sub-resource and is cleared on every top-level
  navigation, so the residual DNS-rebinding window is bounded to "within the
  currently loaded page" rather than eliminated outright. Override with
  `BASELITH_BROWSER_ALLOW_INTERNAL=true`.
- **Web scraper (Playwright fetcher)** — the same all-requests pattern as
  BrowserAgent (no per-host cache: scraper page loads are typically
  shorter-lived), gated by `ScraperConfig.block_private_ips` (default `True`).
  See [Web Scraper](../core-modules/scraper.md#security-ssrf-protection).

`baselith.core.security.ssrf` (`assert_url_safe`/`assert_url_safe_async`) and
`baselith.core.security.http.create_hardened_async_client` are the unified guard other
outbound call sites build on — full API reference in [Security & Encryption
§SSRF Protection](../core-modules/security.md#ssrf-protection):

- **OIDC discovery** (`baselith.core.auth.oidc`) — the issuer and the `jwks_uri` read
  back from its discovery document (attacker-influenced if the issuer or its
  DNS is ever compromised) are both screened via `_assert_issuer_safe()`
  before any HTTP call. Every OIDC HTTP call goes through the pinning path —
  PyJWT's own `PyJWKClient` (which fetches via `urllib.request.urlopen`,
  invisible to this guard) is not used. No opt-out; a self-hosted IdP on an
  internal network needs an externally reachable JWKS/discovery endpoint.
  The token's `kid` is read from an *unverified* header, so a re-fetch on an
  unknown `kid` is rate-limited: at most one forced refresh per **60 s**,
  single-flight across concurrent verifications, and a failed fetch is not
  retried for **5 s**. A forged token therefore cannot turn into an outbound
  IdP call; a genuine key rotation is picked up at most 60 s late.
- **A2A client** (`baselith.core.a2a.client.A2AClient`) — see [A2A Client](../core-modules/a2a.md);
  gated by `A2AClientConfig.allow_internal_endpoints` (env
  `A2A_ALLOW_INTERNAL_ENDPOINTS`). Unset, the default is environment-aware:
  internal hosts stay allowed in development for peer meshes but are denied in
  production, matching the MCP/webhook deny-by-default posture. An explicit env
  var overrides in both directions.
- **MCP Streamable HTTP transport** (`baselith.core.mcp.http_client_transport`) — see
  [MCP](../core-modules/mcp.md#ssrf-guard-streamable-http-transport); gated by
  `MCP_ALLOW_INTERNAL_ENDPOINTS` (default off).
- **Fine-tuning providers** (`baselith.core.finetuning.providers.TogetherProvider`) —
  hardcoded public SaaS endpoints; the guard is defense-in-depth with no
  functional impact.
- **Plugin exporters** (`baselith.core.plugins.exporters.router`) — the GitHub →
  marketplace JWT exchange always targets `OFFICIAL_MARKETPLACE_URL`, now
  additionally hardened against a compromised/misconfigured marketplace URL.

### SSRF unification — migration notes

This release replaced two independent, partially-overlapping SSRF
implementations (browser agent, webhook dispatcher) with the single
`baselith.core.security.ssrf`/`baselith.core.security.http` module documented above, and
adopted it on every outbound-URL call site the audit found. Practical
consequences when upgrading:

- **New default-deny on previously-unguarded call sites.** OIDC discovery/
  JWKS, the A2A-adjacent fine-tuning providers, the plugin exporters'
  and marketplace JWT exchange now
  reject internal/loopback/link-local/metadata destinations by default. If
  any of these legitimately need to reach an internal host in your
  deployment (a self-hosted fine-tuning mirror, an internal marketplace, a
  LAN Ollama instance, an internal webhook receiver), set the corresponding
  opt-out env var (see below) — OIDC and the fine-tuning/exporter call
  sites have no opt-out (see bullets above).
- **Malformed URLs are now rejected even with `block_private_ips=False`.**
  The web-scraper's `check_ssrf_safe`/`get_pinned_url_for_host` route through
  `resolve_pinned_target`, whose scheme/host parsing (`_parse_and_screen`)
  runs unconditionally — before the `allow_internal` policy check. Disabling
  private-IP blocking no longer implies "accept anything parseable or not".
- **`is_private_ip()` narrowed.** The web-scraper's legacy `is_private_ip()`
  (kept for backward compatibility) now delegates to
  `hostname_is_blocked_literal()`, which recognizes literal blocked names
  (`localhost`, `broadcasthost`, `*.localhost`) and literal internal IPs, but
  no longer pattern-matches hostname suffixes like `.local`/`.internal`. The
  enforced SSRF path (`check_ssrf_safe`/`get_pinned_url_for_host`) is
  unaffected — it still resolves DNS and blocks on the resolved IP — so this
  only matters for code calling `is_private_ip()` directly as an offline
  heuristic.
- **`baselith/core/webhooks/ssrf.py` is now a deprecated shim** over
  `baselith.core.security.ssrf` (see [Security & Encryption §Deprecated
  shims](../core-modules/security.md#deprecated-shims)); existing imports
  keep working, but it is deprecated since 1.0 and removed in 2.0, and its
  functions warn on call. Every framework caller (webhook service and
  dispatcher, marketplace registry, webhook router) uses
  `baselith.core.security.ssrf` directly.
- **Hardened clients no longer honor `HTTP_PROXY`/`HTTPS_PROXY` from the
  environment.** `create_hardened_async_client` always builds (or receives) an
  explicit `transport`, and httpx only auto-reads env proxies (`trust_env`)
  when it constructs its own default transport — so an explicit transport
  disables `allow_env_proxies` implicitly. This is intentional: a proxy and
  IP pinning are incompatible (the pinned connection would be handed to the
  proxy instead of the validated address). If you need a proxy, configure it
  on the inner transport you pass in: `create_hardened_async_client(transport=httpx.AsyncHTTPTransport(proxy="http://proxy:3128"))`.

Opt-out for a development environment that legitimately needs one of these
call sites to reach an internal host: see the five `*_ALLOW_INTERNAL*` /
`*_ALLOW_INTERNAL_ENDPOINTS` rows in [Hardening Environment
Flags](#hardening-environment-flags) above for the full list and defaults.

### Log redaction

Sensitive-data redaction is a **structlog processor** (`redact_sensitive`)
installed in both the main pipeline and the foreign-log pre-chain, so it applies
on the FastAPI/uvicorn path — not only the MCP server. It redacts secrets by key
name (recursively) and masks emails, inline `key=secret` and JSON-shaped
`"key": "secret"` patterns in message strings, and the `user:password@` of any URL
quoted in them (`redis://[REDACTED]@host`). A password with an unescaped `/`, `?` or
`#` is not recognised inside running text: escape it in the URL. Gated by
`LOG_MASKING_ENABLED` (default on). Connection strings the code logs on purpose are
scrubbed with `redact_url_credentials()` before logging. It fails closed: a
URL it cannot parse (a bad port, a broken IPv6 host, a password with an
unescaped `/`, `?` or `#`) still has its userinfo
stripped, and if redaction itself fails the serialised config shows
`[REDACTED]` instead of the connection string.

A secret can also sit in the rest of a URL: the query, or the path of a
capability URL (`https://host/api/s/<SECRET>/mcp`), and `httpx` logs every
request URL it sends at INFO as a message argument, out of reach of the
key-based pass. `configure_logging()` therefore mounts a filter on the `httpx`
and `httpcore` loggers that rewrites every URL in the formatted message with
`mask_urls_in_text`: userinfo removed, each path segment kept only when it is
a plain word or a short number and digested otherwise, credential-like query
values replaced by `[REDACTED]`, the fragment dropped. It is idempotent and
fails closed, so a record it cannot mask is written as a withheld notice,
never raw. The MCP client applies the same rule to the server it names in its
own records. See
[Observability › URL masking](../core-modules/observability-module.md#url-masking).

### Transport (production)

`StorageConfig` emits a **warning** (non-fatal) in production when transport is
unencrypted, so upgrades never break but operators get a clear signal:

- Set `DB_SSL_MODE=require` (or `verify-full`) — the default falls back to
  libpq `prefer` (plaintext accepted).
- Use `rediss://` with AUTH/ACL for `CACHE_REDIS_URL`, `GRAPH_DB_URL`,
  `QUEUE_REDIS_URL`. The task queue serializes jobs with pickle, so an
  unauthenticated Redis reachable by an attacker is an RCE path — lock it down.

### Multi-tenant cache isolation

The GraphDB read cache is keyed on the **tenant-scoped** parameters (including
`tenant_id`), so an identical query from a different tenant never collides on a
cached entry.

### API surface

- Interactive docs (`/docs`, `/redoc`, `/openapi.json`) are **disabled in
  production** (enabled otherwise for DX).
- Refresh tokens cannot be replayed as access tokens: `verify_token` enforces a
  `type` claim (`expected_type="access"` by default).
- **A 401 body never says why.** Every rejected credential returns the same
  `"Authentication required."` detail. PyJWT's own text ("Signature
  verification failed", "Audience doesn't match") would tell whoever is probing
  which field to fix next, so it is logged — `jwt_verification_failed` with the
  exception class and its sanitized message — and kept on `__cause__`, never
  returned. See [Error disclosure](../core-modules/auth.md#error-disclosure-the-401-body-says-nothing).
- **Idempotency replay is credential-bound.** The `Idempotency-Key` middleware
  runs before route auth, so its cache key hashes the raw
  `Authorization`/`X-API-Key` header. A caller with **no** credential gets no
  replay at all (nothing stored, nothing served) — otherwise every anonymous
  caller would share one bucket and a guessed key would hand over someone
  else's response. `BASELITH_IDEMPOTENCY_ALLOW_ANONYMOUS=true` re-enables it,
  bucketed per peer address, for deployments that run unauthenticated on
  purpose.
- `API_KEY_ENABLED=false` now actually disables API-key authentication.
- The feedback endpoint caps all persisted fields (query/answer/comment/
  conversation_id) on both the model and the legacy fallback path, and ignores
  unexpected fields (`extra="ignore"`) instead of storing them. `sources` is
  capped at 50 references with per-field limits (a `422` beyond them, on both
  paths), and the graph writes it fans out to run with bounded concurrency, so one
  request cannot occupy the thread pool; the `422` no longer echoes the input.
- **The chat WebSocket is metered per turn.** The quota and cost-control
  middlewares are HTTP-only, so a caller who had spent a daily or monthly quota
  could keep chatting on an open socket, every turn without a token or graph
  ceiling. Each turn now takes a quota unit (identity and tenant; given back
  when the turn did no work) and opens a cost context; a store that cannot
  answer refuses the turn. An inbound frame is bounded (128 K characters, close
  code 1009) before it is parsed, and a frame that is not a JSON object costs an
  `error` frame instead of the connection. See
  [WebSocket Chat](../api/rest.md#websocket-chat-ws-v1chatws).
- **A queued run's chat history belongs to the user who enqueued it.** It used to
  be filed under `anonymous`, so two users posting the same `conversation_id` to
  `POST /agent/async` shared one history. See
  [Async Agent Runs](../core-modules/task-queue.md#async-agent-runs-agentasync).

### Agent-to-agent (A2A) and A2UI

- **A2A dispatch fails closed in production.** With no `BASELITH_A2A_SHARED_SECRET`
  configured, unsigned requests are rejected (`401`) in production unless the
  operator explicitly opts in with `BASELITH_A2A_ALLOW_UNAUTHENTICATED=true`.
  Outside production the previous unauthenticated behavior is preserved for
  trusted-mesh / local use. When a secret is set, HMAC signing is required.
- **A2UI blueprints allow-list URL schemes.** `Link.href` / `Image.src` accept
  only `http`/`https`/`mailto` or relative URLs; `javascript:` / `data:` /
  `vbscript:` (including whitespace/control-char obfuscation) are rejected at
  schema validation, closing the agent-driven XSS path.
- **An A2UI `action` is an event name, never a URL.** `Button.action` and
  `Form.action` accept 1 to 128 characters of `A-Z a-z 0-9 _ . : - /` with no
  URL scheme and no leading `//` (`orders:refund` reads as a scheme and is
  refused; `orders.refund` is not), so a client that renders the value into a form
  or a click handler cannot be made to run script or post elsewhere. `id` is
  capped at 128 characters, and `metadata` / `payload` at 16 KiB of JSON, 8
  levels deep. See [A2A › A2UI](../core-modules/a2a.md#whitelisted-components).
- **Malformed A2A signature headers get the ordinary `401`.** A non-ASCII
  timestamp, nonce, signature or peer id, or a timestamp too long to compare
  with the clock, is refused like a wrong MAC, never answered with a `500`.
- **A2A errors say nothing.** An unhandled exception on the dispatch,
  streaming-dispatch or message paths returns a bare JSON-RPC `-32603`
  `"Internal error"` with no `data`. The exception text — psycopg/redis
  internals, filesystem paths — is logged with `logger.exception` instead of
  being serialized back to the peer, matching what
  `baselith.core.api.errors.unhandled_exception_handler` does on the HTTP surface. See
  [A2A › Error disclosure](../core-modules/a2a.md#error-disclosure).

### Credentials in the clear

A bearer token, API key or cookie is sent over `https`, or over plain `http`
only to loopback, a single-label (compose/same-namespace) name, a
cluster-local name or a name that points at the local machine
(`host.docker.internal`, `host.containers.internal`, `*.localhost`). A URL that embeds `user:password@` counts as a credential too. The rule used to guard the inference client alone; the
MCP Streamable HTTP client, the connector HTTP path and the webhook dispatcher
now share it
([`baselith.core.security.cleartext`](../core-modules/security.md#credentials-in-the-clear)),
and each fails closed before a byte is sent. Webhook endpoints that store a
credential header for a plain-`http` public URL are refused at registration
(`422`) and, for older records, at dispatch with the fixed delivery code
`insecure_credential_transport`. No new setting: the inference client's
`ALLOW_INSECURE_KEY` stays its own, per-service opt-out.

### Webhook delivery records

A delivery record never carries the SSRF guard's resolution result: a blocked
dispatch is stored as the fixed code `ssrf_blocked` and the detail goes to the
operator log, so a `webhooks:write` holder who repoints a public hostname at an
internal name cannot read from `GET /webhooks/deliveries` whether that name
exists or what it resolves to. Records stored by an older build are cut back to
the code when shown. Endpoint `headers` (which may carry the receiver's bearer
token) are returned with their names and every value masked as `***`. See
[Webhooks](../core-modules/webhooks.md#ssrf-protection).

### Child process environment

The settings loader exports every `.env` secret to `os.environ`, and a child
that inherits it inherits them all. Children that run third-party code get an
allowlisted environment instead
([`scrubbed_env`](../core-modules/security.md#child-process-environment)): the
stdio MCP spawner, bundled skill scripts (`PATH`, `HOME`, locale, temp dir and
interpreter encoding switches only) and the marketplace installer's `git clone`
and `pip install`/`pip uninstall` (those keep proxy and CA settings and `PIP_*`
so installs still work). A skill script that read a secret from the process
environment no longer finds it.

### Plugin install

The marketplace installer verifies plugin integrity **before** running
`pip install` (whose build backend executes arbitrary code), runs `git` and
`pip` with a [scrubbed environment](#child-process-environment) (no `.env`
secret reaches the build backend), and uses
`sys.executable -m pip` for both install and uninstall (no PATH hijack). In
production an unsigned plugin is **refused by default** (fail-closed); set
`BASELITH_ALLOW_UNSIGNED_IN_PROD=true` to override, or
`BASELITH_REQUIRE_SIGNED_PLUGINS=true` to reject unsigned plugins in every
environment. The registry URL is additionally run through the SSRF guard —
a host resolving to a loopback/private/metadata address is rejected unless
`BASELITH_MARKETPLACE_ALLOW_INTERNAL=true` (trusted internal registry).

Both admission checks now also cover the **synchronous app-middleware
pre-discovery** (`baselith.core.plugins.app_setup.apply_plugin_app_middleware`), which
imports plugins at app-construction time — before the async loader runs — so a
plugin declaring `setup_app_middleware` reached `exec_module` with
`BASELITH_REQUIRE_PLUGIN_SIGNATURES` entirely bypassed. See [Plugins ›
App-Level Middleware](../core-modules/plugins.md#app-level-middleware).

---

## Incident Response

In case of suspected breach:

1. **Containment**: Immediately revoke compromised tokens/API keys
2. **Analysis**: Examine security logs
3. **Notification**: Inform affected users
4. **Remediation**: Fix the vulnerability
5. **Documentation**: Document incident for future prevention

Revocation has three radii, all on the `AuthManager`:

```python
from baselith.core.auth import get_auth_manager

auth = get_auth_manager()

# One token: blacklist its jti in Redis until it expires
await auth.revoke_token(compromised_token)

# One user, every outstanding access token: bump the epoch stamped into them.
# False means the epoch store was unreachable and the sessions are still live.
ended: bool = await auth.revoke_user_tokens(user_id)

# One API key: persistent Redis tombstone, survives restarts
await auth.api_keys.revoke_key(leaked_api_key)
```

`revoke_user_tokens` wraps `auth.jwt.bump_user_epoch(user_id)`; tokens minted
through `AuthManager.create_token` carry the epoch (`tv` claim), so any token
issued before the bump is refused on its next verification. Refresh tokens are
covered by the same epoch (`issue_refresh_token` stamps it and every rotation
carries it), so a stolen refresh token stops rotating after the bump — and
presenting an already-consumed one revokes its whole family (see
[JWT](#jwt-json-web-token)). For a **federated** (OIDC) identity the same call
records a timestamp the OIDC verifier refuses older tokens against, provided
`CACHE_BACKEND=redis`; revoke one federated token with
`auth.oidc.revoke_token(token)` (see [Auth](../core-modules/auth.md#revoking-a-federated-token)).

**Everyone at once** is a key rotation, not an API call: with a `JWT_KEYS`
ring, add a new `kid`, point `JWT_ACTIVE_KID` at it, and drop the old entry once
its tokens have expired; without a ring, roll `SECRET_KEY` and every session
ends immediately.

---

## Next Steps

- Configure [Observability](observability.md) to monitor security events
- Implement secure backups (see [Deployment](deployment.md))
- Run periodic penetration testing
