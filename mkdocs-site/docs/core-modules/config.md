---
title: Configuration
description: Centralized configuration system with Pydantic Settings
---
<!-- markdownlint-disable MD046 -->

## Overview

The `baselith/core/config` module is the **foundation** of BaselithCore's runtime behavior and operational parameters. It provides a type-safe, centralized configuration management system built on Pydantic Settings, eliminating the anti-pattern of scattered environment variable access throughout the codebase.

**Key Benefits**:

- **Type Safety** - Automatic validation prevents invalid configurations from starting
- **Centralization** - Single source of truth for all runtime settings
- **Secret Protection** - `SecretStr` types prevent accidental logging of sensitive data
- **Testability** - Factory functions enable easy mocking in unit tests
- **Environment Flexibility** - Seamless switching between dev/staging/production configs

**Core Capabilities**:

1. **Lazy Loading** - Configuration objects created only when first accessed, improving startup time
1. **Single `.env` Parse** - Importing `baselith.core.config` loads the `.env` files into `os.environ` exactly once (`baselith.core.config.env.load_project_env`, `override=False` so real env vars win): first the `.env` of the **current working directory** — the project being run, and under `pip install` the only one that exists — then the `.env` at the root of the checkout `core` was imported from, when that is a different file. A key set in both keeps the working directory's value. The working directory is a trusted input — `./plugins` and `configs/plugins.yaml` come from it too — so run the framework from your own project directory. A `.env` is opened once, without following symlinks and without blocking (a FIFO cannot stall the import), and checked on the open descriptor, so the file inspected is the file parsed: it must be a regular file and, on POSIX, belong to the running user (or root) and not be group- or world-writable; a symlinked or otherwise refused file is skipped with a warning, because another local user could point the plugin path, the database or the LLM endpoint elsewhere. `baselith init` writes it with mode `0600`. Config classes no longer declare `env_file`, removing 20+ redundant file parses (~230ms → ~7ms to instantiate all settings classes)
1. **Singleton Pattern** - Same config instance shared across the application, ensuring consistency
1. **Startup Validation** - Pydantic catches misconfigurations before deployment, preventing runtime failures
1. **Secret Management** - Built-in protection against accidental exposure in logs or error messages

### Why Centralized Configuration?

In baselith-cores, configuration sprawl is a critical failure point. Without centralization:

- **Inconsistency**: Different modules interpret the same environment variable differently
- **No Validation**: Type errors and missing values fail silently until production
- **Security Risks**: Secrets appear in stack traces, logs, and monitoring tools
- **Testing Difficulty**: Hard-coded `os.getenv()` calls are nearly impossible to mock properly

The `baselith/core/config` architecture solves these by providing **strongly-typed configuration contracts** that are validated at application startup, not at runtime failure.

## Module Structure

```text
baselith/core/config/
├── __init__.py           # Exports and factory functions
├── base.py               # CoreConfig (CORE_ prefix)
├── app.py                # AppConfig (server, tenancy, telemetry, CHAT_GUARDRAILS_*)
├── guardrails.py         # GuardrailsSettings (GUARDRAILS_ prefix) — the live guards
├── services.py           # LLMConfig (re-exports ChatConfig, VectorStoreConfig, VisionConfig, VoiceConfig)
├── chat.py               # ChatConfig
├── vectorstore.py        # VectorStoreConfig (Qdrant / pgvector)
├── multimodal.py         # VisionConfig, VoiceConfig, FineTuningConfig
├── storage.py            # PostgreSQL, GraphDB (RedisGraph), cache/queue Redis
├── db_pool.py            # DbPoolConfig (DB_POOL_MAX_WAITING, DB_POOL_CHECK_SKIP_SECONDS)
├── retention.py          # RetentionConfig (RETENTION_*_DAYS, RETENTION_DELETE_BATCH_ROWS)
├── audit_sink.py         # AuditSinkConfig (AUDIT_BATCH_SIZE, AUDIT_BATCH_LINGER_MS, AUDIT_QUEUE_SIZE)
├── resilience.py         # Circuit breaker, retry, rate limiting, bulkhead
├── security.py           # Auth, secrets, CORS, rate limits, headers
├── _security_parsers.py  # env-string -> typed credential coercion for security.py
├── _secret_files.py      # <NAME>_FILE source (FileSecretsMixin) for SecurityConfig and StorageConfig credentials
├── _encryption_keys.py   # DATA_ENCRYPTION_KEYS ring check: active id resolves, weak passphrases reported
├── _security_posture.py  # Startup refuse/warn checks over a finished SecurityConfig
├── platform_tenant.py    # PlatformConfig (PLATFORM_TENANT_ID: whose credentials hold platform power)
├── token_lifecycle.py    # TokenLifecycleConfig (JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS, JWT_ACCEPT_LEGACY_SECRET_KEY, OIDC_JWKS_MAX_AGE_SECONDS, AUTH_REVOCATION_CACHE_SECONDS)
├── _collections.py       # csv_list — the parser every NoDecode collection field uses
├── observability.py      # ObservabilityConfig (metric cardinality, trace exemplars, DB spans)
├── orchestration.py      # OrchestrationConfig, RouterConfig
├── processing.py         # ProcessingConfig (documents, web crawling, OCR, NLP)
├── plugins.py            # PluginConfig
├── plugin_updates.py     # PluginUpdateConfig (PLUGIN_UPDATE_ prefix, CORE_UPDATE_REPO, DISTRIBUTION_UPDATE_REPO, SYSTEM_UPGRADE_GUIDE_URL)
├── plugin_update_apply.py # UpdateApplyConfig (UPDATE_APPLY_ prefix, one-click plugin updates)
├── memory.py             # SupermemoryConfig + MemoryRuntimeConfig (MEMORY_ prefix)
├── environment.py        # re-export of baselith/core/utils/runtime_env.py (stdlib-only)
├── drift.py              # suspected-typo detection for environment variables
├── quotas.py             # QuotaConfig + per-key/per-tenant runtime overrides
├── mcp.py                # MCPConfig + MCPServerSpec (declarative MCP_SERVERS registry)
├── sandbox.py            # SandboxConfig (SANDBOX_* incl. cost_per_compute_second, max_* ceilings)
├── webhooks.py           # WebhookConfig (WEBHOOKS_ENABLED, WEBHOOK_STORE, WEBHOOK_*)
├── workflows.py         # WorkflowsConfig (WORKFLOWS_* : catalog, signed trigger, scheduler, limits)
├── user_memory.py        # UserMemoryConfig (USER_MEMORY_* : switch, expiry, limits, model, backend)
├── knowledge.py          # KnowledgeApiConfig (KNOWLEDGE_* : API switch, exposed collections, size caps)
├── compliance.py        # ComplianceConfig (COMPLIANCE_* : inventory switch, registry store, Art. 5 blocking; the settings of the governance artefacts removed in 1.7 bind nothing)
└── ...                   # cache, swarm, reasoning, world_model, etc.
```

The per-module env tables live with the module they configure — e.g. the
declarative `MCP_SERVERS` registry and the `MCP_CLIENT_*` / `MCP_POOL_*` /
`MCP_OAUTH_*` third-party-server limits, and the stdio launch policy
(`MCP_ALLOWED_COMMANDS`, `MCP_STDIO_ALLOWED_DIRS` - empty by default, so no
stdio script runs until an operator approves a directory -,
`MCP_STDIO_TRUSTED_BIN_DIRS`, `MCP_STDIO_ALLOWED_MODULES`,
`MCP_STDIO_ALLOWED_ENV_KEYS`) under
[MCP › Command Allowlist](mcp.md#command-allowlist), the per-reviewer budget
of the tool-list review (`MCP_TOOL_REVIEW_TIMEOUT_SECONDS`, default `2.0`)
under [MCP › Reviewing a server's tool list](mcp.md#tool-list-review), the
durable MCP task store (`MCP_TASK_STORE_BACKEND`: `auto` / `memory` /
`postgres`) under [MCP](mcp.md), and sandbox metering
(`SANDBOX_COST_PER_COMPUTE_SECOND`) and the per-call resource ceilings
(`SANDBOX_MAX_MEMORY_MB`, `SANDBOX_MAX_TMPFS_MB`, `SANDBOX_MAX_TIMEOUT`) under
[Services › Sandbox Configuration](services.md#sandbox-configuration), the
`GUARDRAILS_*` input/output guard settings under
[Guardrails › Configuration](guardrails.md#configuration), and `WEBHOOK_STORE`
and the `WEBHOOK_OUTBOX_*` transactional-outbox settings under
[Webhooks › Configuration](webhooks.md#configuration). The
`PLUGIN_UPDATE_*`, `CORE_UPDATE_REPO`, `DISTRIBUTION_UPDATE_REPO` and
`SYSTEM_UPGRADE_GUIDE_URL` settings read by `get_plugin_update_config()` are listed under
[Plugin Updates › Configuration](plugin-updates.md#configuration).
The run profile (`ORCHESTRATOR_RUN_PROFILE`), the settings beside it and the
`ORCHESTRATOR_LOOP_*` caps are under
[Orchestration › Run policy](orchestration.md#run-policy).

---

## When to Use

Use `baselith/core/config` for defining **static application parameters** that are set at deployment time and remain constant during execution.

**When to Use Configuration For**:

| Use Case                    | Example                               | Why Config                 |
| --------------------------- | ------------------------------------- | -------------------------- |
| **Infrastructure Settings** | Database URLs, Redis connections      | External service addresses |
| **Service Behavior**        | Rate limits, timeouts, retry policies | Operational parameters     |
| **Feature Flags**           | `ENABLE_FEEDBACK=true`                | Gradual rollout control    |
| **LLM Parameters**          | Model names, API keys, endpoints      | Model infrastructure       |
| **Plugin Settings**         | Plugin-specific API keys, thresholds  | Plugin configuration       |

**Consider Alternatives When**:

| Scenario            | Use Instead      | Reason                         |
| ------------------- | ---------------- | ------------------------------ |
| **Runtime State**   | agent state      | Values change during execution |
| **User Data**       | Database models  | Persistent user-specific data  |
| **Dynamic Values**  | In-memory caches | Frequently changing values     |
| **Request Context** | Middleware/DI    | Per-request information        |

**Anti-Patterns (Do NOT Use For)**:

- Session-specific data
- Agent state (use orchestrator state management)
- Temporary flags (use feature flags properly, not config hacks)
- Hard-coded business logic masquerading as "configuration"

---

## Fundamental Principle

All configuration MUST be accessed via **factory functions**, never direct `os.getenv()` calls.

!!! warning "Mandatory Rule"
    **NEVER** use `os.getenv()` directly in business code. Always use factory functions.

**Rationale**:

1. **Type Safety** - Factory returns validated Pydantic models, not optional strings
2. **Lazy Loading** - Configuration loaded only when first accessed, improving cold starts
3. **Singleton Guarantee** - Each factory caches a module-level instance so the same object is shared app-wide
4. **Startup Validation** - Invalid configs fail fast with clear error messages
5. **Mockability** - Tests can easily patch factory functions

```python
# ✅ Correct
from baselith.core.config import get_llm_config
config = get_llm_config()
model = config.model

# ❌ Wrong
import os
model = os.getenv("LLM_MODEL")  # NO!
```

---

## Collection settings: the `NoDecode` + `csv_list` contract {#collection-settings}

**Every new settings field holding a collection of *strings* must follow this
contract.** It is not a style preference — omitting either half reintroduces a
bug that has already shipped. (A field holding a mapping of nested *objects* is
a different case; see [Nested-object settings](#nested-object-settings) below.)

pydantic-settings treats any collection-typed field as *complex* and
JSON-decodes its raw environment value inside `EnvSettingsSource` — **before any
`field_validator` runs**. So a field that looks like it accepts a comma-separated
list does not: `FOO=a,b` raises `SettingsError` out of the **whole settings
class**, not just that field, and a class is usually a whole subsystem's
configuration. A blank value fails identically, which means an operator who
copies `.env.example` verbatim can break a subsystem by leaving a key empty.

Both halves are required:

```python
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode

from baselith.core.config._collections import csv_list


class ObservabilityConfig(BaseSettings):
    # 1. NoDecode — hand the raw string through untouched
    metrics_tenant_label_allowlist: Annotated[set[str], NoDecode] = Field(
        default_factory=set,
        alias="METRICS_TENANT_LABEL_ALLOWLIST",
    )

    # 2. a mode="before" validator that actually parses it
    @field_validator("metrics_tenant_label_allowlist", mode="before")
    @classmethod
    def _parse_allowlist(cls, value: object) -> object:
        return csv_list(value)
```

`csv_list` (`baselith/core/config/_collections.py`) normalises to a list of trimmed,
non-empty strings:

| Input | Result |
|---|---|
| `"core.,plugins."` | `['core.', 'plugins.']` |
| `"  "` (blank) | `[]` |
| `'["a", "b"]'` | `['a', 'b']` |
| an already-built list, or any non-string | returned unchanged |

The JSON form is still accepted on purpose: deployments configured against the
previous behaviour have one in their environment (`.env.example` itself ships
`TRUSTED_HOSTS=["localhost","127.0.0.1"]`), and `NoDecode` would otherwise hand
them the single-element list `['["localhost","127.0.0.1"]']`.

!!! warning "`csv_list` splits on a literal comma"
    A value that legitimately contains a comma cannot be expressed in the CSV
    form — a credential, an algorithm token, a description. Use the **JSON array**
    form for those:

    ```bash
    # Wrong: split into two useless entries
    SOME_KEYS=abc,def-with,comma

    # Right
    SOME_KEYS=["abc", "def-with,comma"]
    ```

### Nested-object settings are JSON-only {#nested-object-settings}

The contract above covers collections of **strings**, where a comma-separated
spelling is meaningful. A setting whose value is a mapping of *objects* has no CSV
spelling, so it keeps pydantic-settings' JSON decoding untouched — and a non-JSON
value still raises `SettingsError` out of the whole settings class:

| Setting | Shape | Module |
|---|---|---|
| `MCP_SERVERS` | `dict[str, MCPServerSpec]` | `baselith/core/config/mcp.py` |
| `PLUGIN_PLUGIN_CONFIGS` | `dict[str, dict[str, Any]]` | `baselith/core/config/plugins.py` |
| `WORLD_MODEL_RISK_WEIGHTS` | `dict[str, float]` | `baselith/core/config/world_model.py` |

```bash
# Raises SettingsError out of the whole MCPConfig
MCP_SERVERS=weather

# The only accepted form
MCP_SERVERS='{"weather": {"command": "python", "args": ["/srv/mcp/weather_server.py"], "autonomy_category": "read_only"}}'
```

Each `MCPServerSpec` is validated when `MCPConfig` is built. An entry that leaves
`autonomy_category` out gets `destructive`, the most restrictive category, so a
server whose tools only read states `read_only` as above; a value that is not one
of `read_only`, `mutating`, `destructive`, `external_side_effect` or `self_modify`
raises a `ValidationError` out of `MCPConfig`. See
[MCP › `MCP_SERVERS`](mcp.md#declarative-external-server-registry-mcp_servers).

Adding a `csv_list` validator to one of these would be wrong, not merely
unnecessary: `csv_list` returns a list of strings, and the field needs a mapping.
If a future nested-object setting needs a friendlier spelling, give it its own
`mode="before"` validator — `OIDC_ROLE_MAP` is the precedent, parsing
`idp_role:app_role` pairs into a `dict[str, str]` under the same `NoDecode`.

---

## Factory Functions

Each domain module exposes a factory function. The most commonly used ones
exported from `baselith.core.config` (the full set also covers events, MCP, processing,
reasoning, sandbox, scraper, swarm, webhooks, world-model, vision and voice):

```python
from baselith.core.config import (
    get_core_config,          # CoreConfig
    get_app_config,           # AppConfig
    get_llm_config,           # LLMConfig
    get_vectorstore_config,   # VectorStoreConfig
    get_chat_config,          # ChatConfig
    get_storage_config,       # StorageConfig
    get_cache_config,         # CacheConfig
    get_resilience_config,    # ResilienceConfig
    get_security_config,      # SecurityConfig
    get_orchestration_config, # OrchestrationConfig
    get_router_config,        # RouterConfig
    get_plugin_config,        # PluginConfig
    get_supermemory_config,   # SupermemoryConfig
)
```

Most factories use a module-level singleton guard (created on first call). A
few (e.g. `get_supermemory_config`) use `functools.lru_cache`. Either way, the
result is a single shared instance per process.

### Scoped overrides (`override_config`)

The shared instance is right for a deployment and wrong for code that needs a
different configuration for a while: a test, a script that builds two clients
side by side, an application embedding the framework with its own settings.
`override_config` injects settings objects for the duration of a `with` block,
without patching any import path:

```python
from baselith.core.config import LLMConfig, StorageConfig, override_config

with override_config(LLMConfig(provider="ollama", model="llama3"), StorageConfig()):
    service = LLMService()  # get_llm_config() returns the injected LLMConfig
```

- The scope is a `ContextVar`: blocks nest (the inner one wins for the classes
  it names), asyncio tasks created inside the block inherit it, and concurrent
  requests or tests never see each other's overrides. `asyncio.to_thread`
  copies the context; a bare `ThreadPoolExecutor` does not.
- An override answers for its own class and for every settings class it
  derives from; an exact-class instance wins over a subclass for its base.
  Two instances of one class in the same call raise `ValueError`.
- Outside the block nothing changed: the cached process-wide instance is
  never replaced.
- Every accessor in `baselith.core.config` is decorated with
  `@overridable(<ConfigClass>)` (`baselith.core.config.overrides`), outermost
  above any `lru_cache`, and `tests/unit/core/config/test_overrides.py` fails
  if a new `get_*` accessor returning a settings class is not. A value
  captured at import time (a module-level `x = get_x_config()`) cannot see an
  override.

### Building a settings object in code {#settings-in-code}

A field that reads its value from an alias (`VOICE_OPENAI_API_KEY`,
`WEBHOOK_ALLOW_INTERNAL`, …) also accepts its Python name as a keyword:

```python
from pydantic import SecretStr
from baselith.core.config import override_config
from baselith.core.config.multimodal import VoiceConfig

with override_config(VoiceConfig(openai_api_key=SecretStr("sk-..."))):
    ...
```

The keyword beats the environment, and a value given under the alias wins over
one given by name. Every aliased class derives from `AliasedSettings`
(`baselith.core.config._aliased`), which renames the keyword to the field's
primary alias before validation. It deliberately does not set
`populate_by_name`: in pydantic-settings that would also make the environment
source read `<env_prefix><field_name>`, and for the classes whose aliases are
complete variable names it would turn bare names such as `ENABLED` or
`ALLOW_INTERNAL` into live settings. The environment names a class reads stay
exactly the ones it declares. `tests/unit/core/config/test_aliased_settings.py`
fails if a new aliased class drops keywords again.

---

## Configuration Modules

### Core Config

`CoreConfig` uses the `CORE_` env prefix.

```python
from baselith.core.config import get_core_config

config = get_core_config()

print(config.debug)           # bool          (CORE_DEBUG)
print(config.log_level)       # "INFO"        (CORE_LOG_LEVEL)
print(config.app_name)        # "Baselith-Core" (CORE_APP_NAME)
print(config.deterministic_mode)  # bool      (CORE_DETERMINISTIC_MODE)
```

Constructing `CoreConfig` creates no directories: every subsystem that writes
under `data/` (bootstrap state, SQLite stores, checkpoints, fine-tuning exports)
creates its own parent directory on first write. `CORE_PLUGIN_DIR`,
`CORE_DOCUMENTS_DIR` and `CORE_MAX_WORKERS` bind but are **Deprecated, no
effect**: nothing reads them — the plugin loader reads `PLUGIN_PLUGINS_PATH`, resolved by `baselith.core.config.plugins.plugins_root()` (the variable, else `./plugins`, else the installed `baselith/plugins`), which the `baselith plugin` commands share. Thread pools are sized by
`BASELITH_INFERENCE_THREADS` (model inference) and `OMP_NUM_THREADS` (math
libraries, split across web workers automatically — see
[Runtime tuning](../advanced/runtime-tuning.md)).

**`.env` Variables**:

```env
CORE_DEBUG=true
CORE_LOG_LEVEL=INFO
CORE_APP_NAME=Baselith-Core
CORE_DETERMINISTIC_MODE=false
```

---

### App Config

`AppConfig` holds server, multi-tenancy, telemetry, cost-control, and
chat settings. Fields use explicit aliases (no shared prefix). Its
`CHAT_GUARDRAILS_*` fields configure only the keyword guard of the opt-in
`baselith/core/chat` RAG pipeline; the guards every request runs read `GUARDRAILS_*`
(`baselith/core/config/guardrails.py`).

```python
from baselith.core.config import get_app_config

config = get_app_config()

print(config.host)                      # "0.0.0.0"  (HOST)
print(config.port)                      # 8000       (PORT)
print(config.strict_tenant_isolation)   # True       (STRICT_TENANT_ISOLATION)
print(config.telemetry_enabled)         # False      (TELEMETRY_ENABLED)
print(config.telemetry_traces_sample_rate)  # 1.0 dev / 0.1 production (TELEMETRY_TRACES_SAMPLE_RATE)
print(config.cost_control_enabled)      # True       (COST_CONTROL_ENABLED)
print(config.chat_error_status_codes)   # False      (CHAT_ERROR_STATUS_CODES)
print(config.timezone)                  # ZoneInfo (derived from APP_TIMEZONE)
```

**`.env` Variables**:

```env
HOST=0.0.0.0
PORT=8000

# Landing: path GET / redirects to (307). Empty = the root keeps answering 404,
# because no route is registered there.
BASELITH_ROOT_REDIRECT=

# Multi-Tenancy (Default: true) — lives on AppConfig
STRICT_TENANT_ISOLATION=true

# Telemetry
TELEMETRY_ENABLED=false
TELEMETRY_OTEL_ENDPOINT=http://localhost:4317
TELEMETRY_OTEL_PROTOCOL=grpc        # or http/protobuf (endpoint port becomes 4318)
TELEMETRY_LOGS_ENABLED=false        # OTLP log-record export, alongside stdout
TELEMETRY_DB_SPANS_ENABLED=false    # a span per SQL statement, never its text
# Head sampling ratio. Unset: 1.0 outside production, 0.1 when APP_ENV /
# ENVIRONMENT resolves to production (unknown names count as production).
# TELEMETRY_TRACES_SAMPLE_RATE=
SENTRY_DSN=
SENTRY_SEND_CONTENT=false           # true: also send error and log text to Sentry, masked

# Cost control
COST_CONTROL_ENABLED=true          # Alias: LLM_BUDGET_ENABLED
# The token cap of a request is ORCHESTRATOR_LOOP_MAX_TOKENS (400000).
# AGENT_MAX_TOKENS / LLM_BUDGET_MAX_TOKENS, a second cap next to it, is unset
# by default, deprecated since 1.10 and removed in 2.0.
CHAT_ERROR_STATUS_CODES=false      # true: a failed /chat run answers 429, 503 or 500

APP_TIMEZONE=Europe/Rome

# HTTP SSE streams (/chat/stream, /runs/{id}/events)
CHAT_STREAM_TIMEOUT_SECONDS=300    # wall clock of one chat stream
SSE_HEARTBEAT_SECONDS=15           # silence before a `: keepalive` comment
```

!!! tip "Multi-Tenancy"
    `STRICT_TENANT_ISOLATION` is enabled by default and is an `AppConfig`
    field. It ensures every database query and event respects the current
    tenant context. Set to `false` only for single-tenant migrations.

---

### Services Config (LLM / VectorStore / Chat)

These live in `baselith/core/config/services.py`. `LLMConfig` uses the `LLM_` prefix,
`VectorStoreConfig` the `VECTORSTORE_` prefix, and `ChatConfig` the `CHAT_`
prefix. `VectorStoreConfig` and `ChatConfig` themselves now live in
`baselith/core/config/vectorstore.py` and `baselith/core/config/chat.py` (extracted for the
file-size cap); `baselith.core.config.services` re-exports both, so existing imports are
unchanged.

```python
from baselith.core.config import get_llm_config, get_vectorstore_config

llm = get_llm_config()
print(llm.provider)            # "ollama"     (LLM_PROVIDER)
print(llm.model)               # "llama3.2"   (LLM_MODEL)
print(llm.api_key)             # SecretStr | None (LLM_API_KEY / LLM_OPENAI_API_KEY)
print(llm.api_base)            # None         (LLM_API_BASE — the DEFAULT provider's endpoint)
print(llm.ollama_api_base)     # None         (LLM_OLLAMA_API_BASE)
print(llm.vllm_api_base)       # None         (LLM_VLLM_API_BASE — required for vllm)
print(llm.preflight)           # "auto"       (LLM_PREFLIGHT — startup posture check)
print(llm.temperature)         # 0.7          (LLM_TEMPERATURE)

vs = get_vectorstore_config()
print(vs.collection_name)      # "documents"  (VECTORSTORE_COLLECTION_NAME)
print(vs.host)                 # "localhost"  (VECTORSTORE_HOST / VECTORSTORE_QDRANT_HOST)
print(vs.port)                 # 6333         (VECTORSTORE_PORT)
print(vs.embedding_model)      # "BAAI/bge-m3"
print(vs.embedding_dim)        # 1024         (VECTORSTORE_EMBEDDING_DIM)
print(vs.qdrant_api_key)       # SecretStr | None (BASELITH_QDRANT_API_KEY / QDRANT_API_KEY)
```

`qdrant_api_key` binds from `BASELITH_QDRANT_API_KEY` — the name the Helm chart
puts in the release Secret and the inference settings read — and from the
unprefixed `QDRANT_API_KEY`; the prefixed name wins when both are set. A
release with its own Qdrant (`qdrant.enabled`) therefore authenticates the
vector store and the inference client with the same key.

**`.env` Variables**:

```env
LLM_PROVIDER=ollama
LLM_MODEL=llama3.2
# LLM_API_BASE is the endpoint of LLM_PROVIDER, not a global base URL. With
# LLM_PROVIDER=openai it reaches any OpenAI-compatible gateway (Azure OpenAI,
# LiteLLM, OpenRouter); empty keeps the SDK default. Self-hosted vLLM has its
# own provider (LLM_PROVIDER=vllm) and its own endpoint below.
LLM_API_BASE=http://localhost:11434
LLM_OLLAMA_API_BASE=                 # Ollama's own endpoint when it is NOT the default
LLM_VLLM_API_BASE=                   # vLLM server (http://gpu-host:8000/v1); no default
LLM_VLLM_ENDPOINTS=                  # several vLLM servers, comma-separated; routed by model
LLM_VLLM_API_KEY=                    # The server's --api-key (alias VLLM_API_KEY); empty = keyless
LLM_VLLM_NATIVE_TOOLS=true           # false unless vLLM runs --enable-auto-tool-choice
LLM_VLLM_ENABLE_THINKING=            # false = no reasoning before the answer on every vLLM request (unset = server default)
LLM_API_KEY=sk-...                   # Alias: LLM_OPENAI_API_KEY
LLM_OPENAI_REASONING_EFFORT=none       # Default reasoning_effort on OpenAI requests (empty = not sent; skipped for gpt-3/gpt-4)
LLM_OPENAI_API=chat                   # Wire API of the openai provider: chat (Chat Completions) or responses (Responses API)
LLM_FALLBACK_STAGE_TIMEOUT=          # Per-stage bound for LLM_FALLBACK_CHAIN (unset = a share of the total)
LLM_FALLBACK_TOTAL_TIMEOUT=          # Whole-chain wall clock (unset = LLM_REQUEST_TIMEOUT)
LLM_ENABLE_NATIVE_TOOLS=true         # Native tool-calling in LLMService.generate() (default on)
LLM_VLLM_LIVE_STREAM_MODELS=         # Regex of vLLM models known not to reason inline (stream live)
LLM_STREAM_AGENT_TEXT=true           # Stream agent text token by token (false = one TextDelta per turn)
LLM_MAX_CONCURRENT_REQUESTS=0        # Max in-flight provider calls per process (0 = unlimited)

# Anthropic serving backend: 'api' (default, needs ANTHROPIC_API_KEY),
# 'bedrock' / 'vertex' (the SDK's native cloud clients — AWS SigV4 /
# Google ADC credential chain, no Anthropic key).
LLM_ANTHROPIC_BACKEND=api
LLM_ANTHROPIC_AWS_REGION=            # Bedrock region (unset = SDK's AWS_REGION)
LLM_ANTHROPIC_VERTEX_PROJECT=        # Vertex project (unset = GOOGLE_CLOUD_PROJECT)
LLM_ANTHROPIC_VERTEX_REGION=         # Vertex region (unset = CLOUD_ML_REGION)
LLM_ANTHROPIC_BETAS=                 # Beta flags on every Anthropic request, comma-separated or JSON array (empty = stable endpoint)
LLM_ANTHROPIC_EXTRA_HEADERS=         # JSON object of extra Anthropic request headers (SecretStr; empty = none)

VECTORSTORE_COLLECTION_NAME=documents
VECTORSTORE_HOST=localhost           # Alias: VECTORSTORE_QDRANT_HOST
VECTORSTORE_PORT=6333
VECTORSTORE_EMBEDDING_MODEL=BAAI/bge-m3
VECTORSTORE_EMBEDDING_DIM=1024
VECTORSTORE_EMBEDDING_FALLBACK_MODEL=sentence-transformers/all-MiniLM-L6-v2
VECTORSTORE_EMBEDDING_FALLBACK_DIM=384

# Managed/remote Qdrant — both unset for the loopback compose default
QDRANT_API_KEY=                      # SecretStr; API key for managed/remote Qdrant
QDRANT_HTTPS=false                   # Use TLS for the Qdrant REST endpoint
QDRANT_PREFER_GRPC=false             # Use gRPC (VECTORSTORE_GRPC_PORT) instead of REST
VECTORSTORE_TIMEOUT_SECONDS=30.0     # Per-request deadline for vector store calls
VECTORSTORE_SEARCH_CACHE_ENABLED=true  # Cache vector search results in Redis
VECTORSTORE_SEARCH_CACHE_TTL=300     # Cached result lifetime in seconds (>= 1)
VECTORSTORE_HYBRID_SEARCH=false      # Match the question's words too (see Services › Hybrid Search)
VECTORSTORE_HIERARCHICAL_CHUNKS=false  # Search small chunks, return the passage around them

CHAT_SPECULATIVE_RETRIEVAL=false     # Search while the intent is classified; cancelled if not retrieval
CHAT_HISTORY_TRIM_STEP=1             # Turns dropped at once when CHAT_MEMORY_MAX_TURNS overflows (1 = slide)
CHAT_HISTORY_MAX_MESSAGE_CHARS=12000 # Longest past message replayed; the middle of a longer one is left out (0 = whole)
```

!!! note "Two chat switches for time to first token"
    `speculative_retrieval` (default `False`, env `CHAT_SPECULATIVE_RETRIEVAL`)
    starts the default intent's embedding and vector search while the classifier
    runs, keeps the result when the intent resolves to retrieval and cancels it
    otherwise (a follow-up under `CHAT_QUERY_CONDENSATION=llm` is not prefetched,
    since its search text costs a model call) — see
    [Orchestration › Speculative retrieval](orchestration.md#speculative-retrieval-chat_speculative_retrieval-default-false).
    `history_trim_step` (default `1`, `ge=1`, env `CHAT_HISTORY_TRIM_STEP`) drops
    that many turns at once when the history window overflows, which keeps the
    start of the history fixed between drops so a provider's prompt cache can read
    it back — see
    [Chat › Conversation history and the prompt cache](chat.md#conversation-history-and-the-prompt-cache).
    Both default to the behaviour before they existed.

!!! note "Hybrid search"
    `hybrid_search` (default `False`, env `VECTORSTORE_HYBRID_SEARCH`) adds a keyword
    search to every vector search that knows its question. New collections get a
    keyword index while it is on; an existing one needs
    `baselith vectorstore enable-hybrid` once, and is searched by vector until then.
    See [Services › Hybrid Search](services.md#hybrid-search).

!!! note "Hierarchical chunks"
    `hierarchical_chunks` (default `False`, env `VECTORSTORE_HIERARCHICAL_CHUNKS`)
    changes how documents are cut when they are **indexed**; a search recognises them
    by itself. See [Services › Hierarchical
    Chunking](services.md#hierarchical-chunking-small-to-big-retrieval).

!!! note "Search result cache switches"
    `search_cache_enabled` (default `True`, env
    `VECTORSTORE_SEARCH_CACHE_ENABLED`) and `search_cache_ttl` (default `300`
    seconds, `ge=1`, env `VECTORSTORE_SEARCH_CACHE_TTL`) are declared
    `VectorStoreConfig` fields. The search orchestrator and the vector store
    service always read them with `getattr`, but until now neither was
    declared. The model ignores unknown keys (`extra="ignore"`), so an
    env-driven deployment could not disable the cache or change its TTL, and
    setting either variable did nothing. A TTL of `0` is rejected because some
    cache backends read `0` as "never expire". See
    [Services › Search Result Cache](services.md#search-result-cache).

!!! note "What the request timeout measures"
    `request_timeout` (default `120`, env `LLM_REQUEST_TIMEOUT`) is the longest
    silence accepted from a provider. For a reply that is not streamed that is the
    whole call. Anthropic replies are always read as a stream, so a long answer is
    not cut off by it: see
    [Services › Retry & Circuit-Breaker Layering](services.md#retry-circuit-breaker-layering).

!!! note "Bounding LLM concurrency"
    `max_concurrent_requests` (default `0` = unlimited, env
    `LLM_MAX_CONCURRENT_REQUESTS`) caps simultaneously in-flight
    provider calls **per process** with a semaphore around the provider
    round-trip: plain generation, tool and structured calls, agent turns, and
    streams for as long as they are open. Token budgets and rate limits bound spend per
    request/minute, but nothing bounded concurrency: a burst of requests
    opened that many provider calls at once. The slot is held only for the
    provider call itself, not across retry backoff — see
    [Services › Concurrency Cap](services.md#concurrency-cap-per-process).

!!! note "Anthropic on Bedrock / Vertex"
    `anthropic_backend` (default `"api"`, env `LLM_ANTHROPIC_BACKEND`) selects
    how Anthropic models are served. `bedrock` and `vertex` authenticate
    through the cloud's own credential chain and **require no Anthropic API
    key**; each region/project field defers to the SDK's own env resolution
    (`AWS_REGION` / `GOOGLE_CLOUD_PROJECT` / `CLOUD_ML_REGION`) when unset.
    `anthropic_betas` (`LLM_ANTHROPIC_BETAS`) and `anthropic_extra_headers`
    (`LLM_ANTHROPIC_EXTRA_HEADERS`, a `SecretStr`) add beta flags and gateway
    headers to every Anthropic request; both default to empty.
    See [Services › Anthropic serving backends](services.md#anthropic-serving-backends-llm_anthropic_backend).

!!! note "OpenAI wire API"
    `openai_api` (default `"chat"`, env `LLM_OPENAI_API`) selects the API the
    `openai` provider speaks: `chat` is Chat Completions, unchanged;
    `responses` is the stateless Responses API (`store=false`), which also maps
    the per-call `effort` hint to `reasoning.effort`. A fallback stage
    `openai:<model>` follows the same setting.
    See [Services › OpenAI Responses API](services.md#openai-responses-api-llm_openai_api).

!!! note "Remote Qdrant: auth, TLS, deadline"
    `qdrant_api_key` (`SecretStr`), `qdrant_https` and
    `request_timeout_seconds` (default `30.0`) are forwarded to
    `AsyncQdrantClient` as `api_key`/`https`/`timeout`, so a managed or remote
    Qdrant instance works with authentication and TLS, and a hung server fails
    fast into the retry/circuit-breaker wrappers instead of stalling callers.
    See [Services › VectorStore](services.md#vectorstore-service).

---

### Processing Config

`ProcessingConfig` (`baselith/core/config/processing.py`) holds document ingestion, web
crawling, OCR, and NLP settings. Filesystem PDF ingestion uses
`DOCUMENTS_PDF_READER=auto` by default: Docling is included in the `documents`
extra and full Docker image, while the legacy pypdf/OCR path remains the
fallback for minimal installs or parser failures.

```env
DOCUMENTS_EXTENSIONS=pdf,docx,txt,md
DOCUMENTS_PDF_READER=auto            # auto | pypdf | docling
DOCLING_TARGET_CHUNK_TOKENS=240      # embedding-sized Docling chunks
DOCLING_CONTEXT_TOKENS=520           # retrieved prompt context budget
```

`auto` is the compatibility setting: it improves PDF structure in the standard
document runtime without making Docling mandatory for every minimal core
installation. See
[Services › PDF Reader Strategy](services.md#pdf-reader-strategy) for the
runtime indexing behavior.

The Notion document source reads three more settings from the same object:
`NOTION_API_TOKEN` (a `SecretStr`; the source stays inert without it),
`NOTION_ROOT_PAGE_IDS` (comma-separated, empty = every page shared with the
integration) and `NOTION_MAX_PAGES`. See [Services › Notion
source](services.md#notion-source).

---

### Workflows and Knowledge API Config

Two opt-in surfaces have their own settings classes, both read through a
`get_*_config()` factory and both off until their switch is set:

- `WorkflowsConfig` (`baselith/core/config/workflows.py`, `WORKFLOWS_` prefix) holds the
  catalog directory, the master secret of the inbound trigger (a `SecretStr`),
  the scheduler switch (one replica runs each fire with `CACHE_BACKEND=redis`)
  and interval, the per-run timeout and concurrency cap, the
  run-history size, the HTTP-node credentials (a `SecretStr` holding JSON, each
  credential bound to the hosts it may be sent to),
  the outbound-HTTP SSRF override, the `CODE`-node switch and
  `WORKFLOWS_AUTONOMY_LEVEL` (empty by default: no workflow node is held for
  approval; set to `supervised`, `semi_autonomous` or `fully_autonomous` and a
  catalog run carries that approval policy, so `HTTP` writes and `CODE` nodes
  ask for approval like `TOOL` nodes). See [Workflow
  Catalog & API](workflow-catalog.md#enabling).
- `KnowledgeApiConfig` (`baselith/core/config/knowledge.py`, `KNOWLEDGE_` prefix) holds
  the API switch, the collections a client may name besides the default one
  (`KNOWLEDGE_COLLECTIONS`, a comma list that follows the [`NoDecode` +
  `csv_list` contract](#collection-settings)), and the upload and text size
  limits. See [Knowledge API](knowledge-api.md#enabling).

Every field of both is in the [generated
reference](../getting-started/configuration.md).

### User Memory Config

`UserMemoryConfig` (`baselith/core/config/memory.py`, `USER_MEMORY_` prefix) holds the
deployment's switch, the expiry (180 days unless set, always finite), how many facts are
kept and told to the model, the model and time limit of the reading, and the backend.
Tenants are switched on over the API, not here. See [User
Memories](user-memories.md#turning-it-on).

---

### Orchestration Config

`OrchestrationConfig` (`baselith/core/config/orchestration.py`) uses the
`ORCHESTRATOR_` env prefix. The same module holds `RouterConfig` (`ROUTER_`
prefix) for the semantic router.

```python
from baselith.core.config import get_orchestration_config

config = get_orchestration_config()

print(config.default_intent)                 # "qa_docs"
print(config.confidence_threshold)           # 0.6
print(config.checkpoint_enabled)             # True   (ORCHESTRATOR_CHECKPOINT_ENABLED)
print(config.checkpoint_backend)             # "auto" (ORCHESTRATOR_CHECKPOINT_BACKEND)
print(config.checkpoint_memory_max_entries)  # 1000   (ORCHESTRATOR_CHECKPOINT_MEMORY_MAX_ENTRIES)
print(config.tool_ledger)                    # "auto" (ORCHESTRATOR_TOOL_LEDGER)
print(config.crew_handoff)                   # "raw"  (ORCHESTRATOR_CREW_HANDOFF; "protected" from 2.0)
```

**`.env` Variables**:

```env
ORCHESTRATOR_DEFAULT_INTENT=qa_docs
ORCHESTRATOR_ENABLE_TELEMETRY=false
ORCHESTRATOR_CONFIDENCE_THRESHOLD=0.6

# Durable checkpointing / human-in-the-loop — ON by default: runs persist
# resumable checkpoints, approval gates pause durably, /approvals is mounted.
ORCHESTRATOR_CHECKPOINT_ENABLED=true
ORCHESTRATOR_CHECKPOINT_BACKEND=auto              # 'postgres' | 'sqlite' | 'memory' | 'auto'
ORCHESTRATOR_CHECKPOINT_SQLITE_PATH=data/checkpoints.db   # 'sqlite' backend only
# Unset (default): auto-resume crashed runs on postgres/sqlite, never on memory.
# ORCHESTRATOR_CHECKPOINT_RESUME_ON_STARTUP=false
ORCHESTRATOR_CHECKPOINT_LEASE_SECONDS=60         # per-run ownership lease, renewed each step
ORCHESTRATOR_CHECKPOINT_HISTORY_ENABLED=false
ORCHESTRATOR_CHECKPOINT_HISTORY_LIMIT=200         # 0 = unlimited snapshots per run
ORCHESTRATOR_CHECKPOINT_MEMORY_MAX_ENTRIES=1000   # retained-run cap, memory backend only

# Backing store for the tool idempotency ledger: 'auto' takes Postgres when
# POSTGRES_ENABLED, else the in-process ledger (warned); 'postgres' fails
# loudly instead; 'memory' is always in-process; 'off' records nothing.
ORCHESTRATOR_TOOL_LEDGER=auto                     # 'auto' | 'postgres' | 'memory' | 'off'

# How a crew (and the group-chat moderator) hands one agent's output to the next:
# 'raw' pastes it in unchanged (default until 2.0); 'protected' bounds it, scans it and wraps
# it in the untrusted-content envelope; 'strict' also withholds each paragraph the
# scan flags as an instruction to the model. A crew's handoff= argument always wins.
ORCHESTRATOR_CREW_HANDOFF=raw                     # 'raw' | 'protected' | 'strict'

# Run the independent units of a durable (checkpointed) run concurrently: workflow
# PARALLEL branches, the tool calls of one model turn (typed Agent and ReAct),
# ITERATION items that ask for concurrency. Off until 2.0, when it becomes the
# default; replay is unchanged either way (steps are keyed by content, not by when
# they ran), so a run recorded under one setting resumes under the other.
ORCHESTRATOR_DURABLE_PARALLEL=false
# The model's context window, which tells how full a run without a token cap is.
# Unset: the published window of the configured model, or 200000 when unknown.
# ORCHESTRATOR_CONTEXT_WINDOW_TOKENS=200000
# Within one model turn, overlap only read-only calls and tools declared
# concurrent=True; a call that can change something runs alone, in order.
# false overlaps every call of the turn.
ORCHESTRATOR_ORDERED_TOOL_CALLS=true
# Width of each of the two dedicated pools blocking work runs on (a synchronous tool
# call; a blocking sandbox run). Unset = cpu_count + 4, at most 32, per pool: what the
# interpreter's default executor had, which neither pool shares any more.
# ORCHESTRATOR_TOOL_THREADS=

# With more tools than this, a 'react' run shows the model a search tool in their
# place and loads what it finds. 0 (default) always shows every tool.
ORCHESTRATOR_TOOL_SEARCH_ABOVE=0
# Find them by meaning (the vector store's embedding model) and not by keyword.
ORCHESTRATOR_TOOL_SEARCH_SEMANTIC=false

# Burst limit on side-effecting tool invocations — opt-in, in-process,
# keyed (tenant, tool); categories destructive / external_side_effect only.
ORCHESTRATOR_TOOL_RATE_LIMIT_ENABLED=false
ORCHESTRATOR_TOOL_RATE_LIMIT_MAX_CALLS=30
ORCHESTRATOR_TOOL_RATE_LIMIT_WINDOW_SECONDS=60
```

!!! note "Checkpointing is on by default"
    `ORCHESTRATOR_CHECKPOINT_ENABLED` defaults to `True` (changed from
    `False`): every chat run persists a resumable checkpoint, approval gates
    pause durably, and the operator-facing `/approvals` API is active in a
    stock deployment. The `auto` backend resolves to Postgres when
    `POSTGRES_ENABLED=true`, else a bounded in-memory store capped at
    `ORCHESTRATOR_CHECKPOINT_MEMORY_MAX_ENTRIES` (default `1000`; oldest
    finished runs evicted first). The `sqlite` backend gives crash-durable
    runs from a single file without a Postgres instance
    (`ORCHESTRATOR_CHECKPOINT_SQLITE_PATH`, default `data/checkpoints.db`).
    Set `ORCHESTRATOR_CHECKPOINT_ENABLED=false` to run without
    checkpointing. Full flow:
    [Orchestration › Durable checkpointing & resume](orchestration.md#durable-checkpointing-resume).

!!! note "`ORCHESTRATOR_DURABLE_PARALLEL` and `ORCHESTRATOR_TOOL_THREADS`"
    `ORCHESTRATOR_DURABLE_PARALLEL` (default `false`) lets a durable run overlap what a
    run without a checkpoint already overlaps; a pause for approval lets the units in
    flight finish their step, and a failure cancels the rest. See
    [Workflows › concurrent durable fan-out](workflows.md#concurrent-durable-fan-out).
    `ORCHESTRATOR_TOOL_THREADS` (unset by default) sizes the dedicated pools of
    synchronous tool calls and of blocking sandbox runs, so a slow tool no longer
    queues the interpreter's default executor that DNS resolution and audit appends
    use ([Agent › how a tool call runs](agent.md#how-a-tool-call-runs)).

!!! note "`ORCHESTRATOR_TOOL_LEDGER` picks who remembers an effectful call"
    The tool idempotency ledger keeps a redelivered or resumed run from
    repeating a payment, a webhook or an email. `auto` (the default) resolves
    to the durable Postgres ledger when `POSTGRES_ENABLED=true` and otherwise
    to the in-process one, **logging the consequence** — deduplication then
    holds inside one worker only. `postgres` refuses to start the ledger it
    cannot build (`DurableLedgerUnavailable`) rather than degrading quietly,
    `memory` is the single-worker/test choice, and `off` disables recording
    entirely. The ledger is process-wide and built on first use. Full flow:
    [Orchestration › Choosing the ledger](orchestration.md#choosing-the-ledger-orchestrator_tool_ledger).

---

### Reasoning Config

`ReasoningConfig` (`baselith/core/config/reasoning.py`, `TOT_` prefix) holds the
defaults of the orchestrator's Tree-of-Thoughts run: `TOT_MAX_DEPTH`,
`TOT_BRANCHING_FACTOR`, `TOT_STRATEGY` and `TOT_ANSWER_SYNTHESIS` (on by
default: one model call writes the answer from the winning path instead of
returning the winning thought as the response). Every field and its default is
in the [configuration reference](../getting-started/configuration.md); how the
handler uses them is in [Reasoning](reasoning.md).

---

### Storage Config

`StorageConfig` covers PostgreSQL, GraphDB (RedisGraph), and the cache/queue
Redis instances. Fields use explicit aliases. The `conninfo` property builds a
PostgreSQL DSN from `database_url` (if set) or the discrete `DB_*` fields.

```python
from baselith.core.config import get_storage_config

config = get_storage_config()

# PostgreSQL
print(config.database_url)        # None or a full URL  (DATABASE_URL)
print(config.db_host)             # "postgres"          (DB_HOST)
print(config.db_name)             # "baselith"          (DB_NAME)
print(config.db_user)             # "baselith"          (DB_USER)
print(config.conninfo)            # "postgresql://..."  (computed)
print(config.postgres_enabled)    # True                (POSTGRES_ENABLED)
print(config.db_rls_enabled)      # False               (DB_RLS_ENABLED)
print(config.db_rls_tenant_scope) # "session"           (DB_RLS_TENANT_SCOPE)
print(config.rls_pooler_conflict())  # None, or why RLS + DB_PREPARED_STATEMENTS=false is refused

# GraphDB (RedisGraph)
print(config.graph_db_url)        # "redis://localhost:6379"  (GRAPH_DB_URL)

# Cache / Queue Redis
print(config.cache_backend)       # "local"  (CACHE_BACKEND)
print(config.cache_redis_url)     # "redis://localhost:6379/1"  (CACHE_REDIS_URL)
print(config.queue_redis_url)     # "redis://localhost:6379/2"  (QUEUE_REDIS_URL)
```

**`.env` Variables**:

```env
POSTGRES_ENABLED=true
DB_HOST=postgres
DB_PORT=5432
DB_NAME=baselith
DB_USER=baselith
DB_PASSWORD=your-strong-password     # Required in production — stored as SecretStr
# DATABASE_URL=postgresql://...      # Optional: overrides the discrete DB_* fields
# DB_RLS_ENABLED=false               # Opt-in: bind app.tenant_id per checkout for Postgres RLS
# DB_RLS_TENANT_SCOPE=session        # 'transaction' behind a transaction-mode pooler (PgBouncer)

GRAPH_DB_ENABLED=true
GRAPH_DB_URL=redis://localhost:6379

CACHE_BACKEND=local                  # default 'local'; set 'redis' to use CACHE_REDIS_URL
CACHE_REDIS_URL=redis://localhost:6379/1
QUEUE_REDIS_URL=redis://localhost:6379/2
```

Three small settings classes refine what `StorageConfig` leaves to defaults; each
has its own getter and is documented where it acts:

| Class (getter) | Variables | Default | What it does |
| --- | --- | --- | --- |
| `DbPoolConfig` (`get_db_pool_config`, `db_pool.py`) | `DB_POOL_MAX_WAITING` | unset = `4 x DB_POOL_MAX_SIZE` | Requests allowed to queue for a pooled connection; the next is refused at once (`503`). `0` is unbounded. See [DB › saturation](db.md#saturation-and-the-liveness-probe) |
| | `DB_POOL_CHECK_SKIP_SECONDS` | `1` | Trust a connection whose last liveness probe is less than this many seconds old (max 60); `0` probes every checkout |
| `RetentionConfig` (`get_retention_config`, `retention.py`) | `RETENTION_CHECKPOINT_DAYS`, `RETENTION_TOOL_LEDGER_DAYS`, `RETENTION_WEBHOOK_DELIVERY_DAYS`, `RETENTION_A2A_TASK_DAYS`, `RETENTION_WEBHOOK_OUTBOX_DAYS` | `0` (keep forever) | Opt-in retention of finished runtime rows; a boot warning names the tables that grow without it. See [Privacy › runtime-state retention](privacy.md#runtime-state-retention-retention_days) |
| | `RETENTION_DELETE_BATCH_ROWS` | `5000` | Rows per `DELETE` of every retention sweep (100 to 100,000) |
| `AuditSinkConfig` (`get_audit_sink_config`, `audit_sink.py`) | `AUDIT_BATCH_SIZE` / `AUDIT_BATCH_LINGER_MS` / `AUDIT_QUEUE_SIZE` | `64` / `0` / `10000` | Group commit of the durable audit sink. See [Audit trail › group commit](audit-trail.md#group-commit) |

`VectorStoreConfig` gains two opt-in Qdrant options, `VECTORSTORE_QDRANT_QUANTIZATION`
(`none`, or `scalar` for new collections) and `VECTORSTORE_QDRANT_HNSW_EF` (`0` =
Qdrant's default); see [Services › vector store](services.md#vectorstore-basic-usage).

!!! warning "Production requirement"
    When the runtime environment resolves to `production` (see [Runtime
    environment](#runtime-environment) — `APP_ENV`/`ENVIRONMENT` set to
    `production`, `prod`, `prd`, `live`, or to any name the framework does not
    recognise) and `POSTGRES_ENABLED=true`, either `DATABASE_URL` or
    `DB_PASSWORD` **must** be set or the application refuses to start.
    `DB_PASSWORD` is stored as `SecretStr` and never appears in logs.

!!! note "Connection strings are redacted on every dump"
    `DATABASE_URL`, `DB_REPLICA_URL`, `GRAPH_DB_URL`, `CACHE_REDIS_URL` and
    `QUEUE_REDIS_URL` can embed `user:password@` userinfo. They stay plain
    `str` — call sites consume them directly as DSNs — so the leak is closed at
    the *serialization* boundary instead: `repr()`, `model_dump()` and
    `model_dump_json()` strip the userinfo and keep only scheme/host/port/path,
    which is what lands in config breadcrumbs, debug output and Sentry frames.
    Attribute access is untouched and still returns the credentialed value.
    `conninfo` is a plain `@property` rather than a `computed_field` for the
    same reason: as a computed field the assembled DSN — password included —
    would ride along in every dump, defeating the `SecretStr` on `DB_PASSWORD`.
    `TaskQueueConfig` (`baselith/core/config/task_queue.py`, which loads the
    same `QUEUE_REDIS_URL` for producers, the worker and the monitor) follows
    the identical contract for `redis_url` and `queue_redis_url`: `repr()`,
    `str()`, `model_dump()` and `model_dump_json()` redact the password, while
    `get_redis_url()` — the accessor the runtime consumers use — returns the
    real URL.

```python
config.cache_redis_url                   # redis://:pw@cache:6379/1  (usable)
config.model_dump()["cache_redis_url"]   # redis://cache:6379/1      (redacted)
```

---

### Cache Config

`baselith/core/config/cache.py` holds three settings classes: `CacheConfig` (`CACHE_`
prefix), `RedisCacheConfig` (`REDIS_` prefix) and `SemanticCacheConfig`
(`SEMANTIC_CACHE_` prefix), each with its own factory.

```python
from baselith.core.config import get_cache_config, get_redis_cache_config

cache = get_cache_config()
print(cache.ttl_default)                  # 300.0  (CACHE_TTL_DEFAULT)
print(cache.maxsize_default)              # 256    (CACHE_MAXSIZE_DEFAULT)
print(cache.cross_worker_single_flight)   # False  (CACHE_CROSS_WORKER_SINGLE_FLIGHT)

redis = get_redis_cache_config()
print(redis.cache_prefix)                 # "baselithcore:cache" (REDIS_CACHE_PREFIX)
print(redis.cache_ttl)                    # 3600.0 (REDIS_CACHE_TTL)
```

**`.env` Variables**:

```env
CACHE_TTL_DEFAULT=300                     # Default TTL (s) for caches
CACHE_MAXSIZE_DEFAULT=256                 # Default max entries for in-memory caches
CACHE_CROSS_WORKER_SINGLE_FLIGHT=false    # Opt-in cross-worker miss coalescing (see below)

REDIS_CACHE_PREFIX=baselithcore:cache
REDIS_CACHE_TTL=3600
REDIS_MAX_CONNECTIONS=50
REDIS_SOCKET_TIMEOUT=5                    # Per-operation read deadline
REDIS_SOCKET_CONNECT_TIMEOUT=2            # TCP connect deadline

SEMANTIC_CACHE_MAXSIZE=1000               # Entries per tenant
SEMANTIC_CACHE_TTL=3600
SEMANTIC_CACHE_THRESHOLD=0.85             # Min similarity (0.0-1.0)
SEMANTIC_CACHE_FINGERPRINT_ENABLED=true   # n-gram fingerprint tier before the embedding scan
SEMANTIC_CACHE_FINGERPRINT_THRESHOLD=0.8  # Min Jaccard of word n-gram fingerprints (0.0-1.0)
```

!!! note "`RedisCacheConfig.url` is redacted on every dump"
    The Redis connection URL (`RedisCacheConfig.url`, env `CACHE_REDIS_URL`,
    default `"redis://localhost:6379/1"`, the same as `StorageConfig.cache_redis_url`) can embed `user:password@` credentials.
    It follows the same contract as the `StorageConfig` DSNs: the attribute
    stays a plain, usable `str`, while `repr()`, `model_dump()` and
    `model_dump_json()` strip the userinfo — so the credential never lands in
    config breadcrumbs, debug output or Sentry frames.

!!! note "Cross-worker single-flight is doubly gated"
    `CACHE_CROSS_WORKER_SINGLE_FLIGHT=true` coalesces cache-miss fills *across*
    workers/pods via a Redis lock, not just within one event loop. It only
    takes effect where the caller's backing cache is genuinely shared (Redis) —
    over a process-local store the losing worker has nothing to read back — and
    it is fail-open: if Redis is unreachable the path degrades to in-process
    coalescing. Full design in
    [Cache — single-flight](cache.md#single-flight-stampede-protection).

---

### Resilience Config

`ResilienceConfig` uses the `RESILIENCE_` prefix.

```python
from baselith.core.config import get_resilience_config

config = get_resilience_config()

# Circuit Breaker
print(config.cb_fail_max)             # 5
print(config.cb_reset_timeout)        # 60

# Rate Limiter
print(config.api_rate_limit)          # 100
print(config.api_rate_window)         # 60

# Retry
print(config.retry_max_attempts)      # 3
print(config.retry_base_delay)        # 1.0
```

---

### Quota Config

`QuotaConfig` (`baselith/core/config/quotas.py`) drives the persistent usage budgets in
[`baselith/core/quotas`](quotas.md). Fields use explicit `QUOTA*` aliases; everything
defaults to off/unlimited.

```env
QUOTAS_ENABLED=false                 # Master switch (default: false)
QUOTA_DAILY_REQUESTS=                # Per-identity request budgets; empty/0 = unlimited
QUOTA_MONTHLY_REQUESTS=
QUOTA_TENANT_DAILY_REQUESTS=         # Per-tenant aggregate request budgets
QUOTA_TENANT_MONTHLY_REQUESTS=
QUOTA_TENANT_DAILY_COST_USD=         # Per-tenant cumulative USD spend budgets
QUOTA_TENANT_MONTHLY_COST_USD=       # (default: unlimited)
QUOTA_IDENTITY_DAILY_COST_USD=       # Per-identity (API key / user) USD spend
QUOTA_IDENTITY_MONTHLY_COST_USD=     # budgets, independent of the tenant aggregate
QUOTA_BACKEND=redis                  # 'redis' (shared across workers) or 'memory'
```

The module also holds the runtime override registries — `set_key_quota` /
`set_tenant_quota` for request limits, `set_tenant_cost_budget` /
`get_tenant_cost_overrides` for tenant USD cost budgets, `set_key_cost_budget`
/ `get_key_cost_overrides` for per-identity USD cost budgets — so a tenant's
or key's plan can be raised or lowered without redeploying. See
[Usage Quotas](quotas.md#configuration) for semantics and enforcement.

---

### Security Config

`SecurityConfig` covers auth, secrets, CORS, rate limiting, and security
headers. Fields use explicit aliases.

The four token-lifecycle knobs (`JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS`,
`JWT_ACCEPT_LEGACY_SECRET_KEY`, `OIDC_JWKS_MAX_AGE_SECONDS`,
`AUTH_REVOCATION_CACHE_SECONDS`) are not on
`SecurityConfig`, which sits at the 500-line cap: they live in
`TokenLifecycleConfig`, read with `get_token_lifecycle_config()` from
`baselith.core.config.token_lifecycle` (and replaceable per scope with
`override_config`). `JWTHandler` and `OIDCVerifier` read it themselves, so
`AuthManager` needs no change.

```python
from baselith.core.config import get_security_config

config = get_security_config()

print(config.secret_key)            # SecretStr | None  (SECRET_KEY)
print(config.auth_required)         # True              (AUTH_REQUIRED)
print(config.jwt_issuer)            # APP_BASE_URL      (JWT_ISSUER)
print(config.jwt_audience)          # None              (JWT_AUDIENCE)
print(config.jwt_strict_validation) # auto              (JWT_STRICT_VALIDATION)
print(config.access_token_lifetime) # 3600              (AUTH_ACCESS_TOKEN_LIFETIME)
print(config.allow_origins)         # []                (ALLOW_ORIGINS)
print(config.trusted_hosts)         # []                (TRUSTED_HOSTS)
print(config.api_keys_user)         # Set[SecretStr]    (API_KEYS_USER)
```

**`.env` Variables**:

```env
SECRET_KEY=...                       # Required when AUTH_REQUIRED=true (min 32 chars)
AUTH_REQUIRED=true
JWT_ISSUER=
JWT_AUDIENCE=
JWT_STRICT_VALIDATION=                # Reject JWTs missing aud/iss; auto-on with AUTH_REQUIRED
JWT_ALGORITHM=HS256                  # EdDSA/RS256/ES256 to split signing from verification
JWT_KEYS=                            # Key ring 'kid=key,...' — SecretStr, redacted like SECRET_KEY
JWT_ACTIVE_KID=                      # Which ring key signs new tokens (every HMAC ring entry needs 32+ chars)
JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS=30   # TokenLifecycleConfig: longest one login's refresh lineage may be rotated; 0 = no cap
JWT_ACCEPT_LEGACY_SECRET_KEY=true       # TokenLifecycleConfig: with a ring, keep verifying kid-less tokens against SECRET_KEY; false retires it
OIDC_JWKS_MAX_AGE_SECONDS=3600          # TokenLifecycleConfig: re-fetch the cached OIDC JWKS after this long (min 60)
AUTH_REVOCATION_CACHE_SECONDS=5         # TokenLifecycleConfig: how long a worker remembers "not revoked" (API key / JWT / OIDC); 0 = off, max 5
AUTH_ACCESS_TOKEN_LIFETIME=3600      # Access-token TTL in seconds (alias: AUTH_SESSION_LIFETIME)
ALLOW_ORIGINS=                       # CORS — empty blocks all cross-origin by default
TRUSTED_HOSTS=                       # Host allowlist; empty = TrustedHostMiddleware not mounted
API_KEYS_USER=key1,key2              # Comma-separated, coerced to Set[SecretStr]
API_KEY_PER_KEY_PRINCIPAL=true       # Each key its own principal (<class>:<12 hex of digest>); false = one shared id per class
SECRET_KEY_FILE=/run/secrets/secret_key   # Read SECRET_KEY from a mounted file (see below); same for the other credentials
AUTH_FAILURE_LIMIT_PER_MINUTE=20     # Per-IP budget for *failed* auth (429 over budget); blank disables
CROSS_ORIGIN_OPENER_POLICY=same-origin-allow-popups   # COOP header; empty omits it
CROSS_ORIGIN_RESOURCE_POLICY=same-origin              # CORP header; same-site for split subdomains, empty omits
METRICS_AUTH_REQUIRED=true           # Basic auth on /metrics
METRICS_USERNAME=metrics             # Scrape-only credential for /metrics
METRICS_PASSWORD=                    # SecretStr; unset (or empty/blank) = only the admin credential opens /metrics
```

**Credentials from files.** Every credential `SecurityConfig` and `StorageConfig`
bind reads a `<NAME>_FILE` variable naming a file that holds the value:
`SECRET_KEY_FILE`, `ADMIN_PASS_FILE`, `ADMIN_PASS_HASHED_FILE`,
`API_KEYS_USER_FILE`, `API_KEYS_ADMIN_FILE`, `API_KEYS_JOB_FILE`,
`API_KEYS_SCOPED_FILE`, `JWT_SIGNING_KEY_FILE`, `JWT_KEYS_FILE`,
`METRICS_PASSWORD_FILE`, `DATA_ENCRYPTION_KEYS_FILE` and (`StorageConfig`)
`DB_PASSWORD_FILE`. It is a settings *source* (`FileSecretsMixin`,
`baselith/core/config/_secret_files.py`) that runs after constructor arguments
and before the environment; the set of qualifying fields is derived from the
types (every `SecretStr`), so a credential added later gets it. The plain
variable wins when both are set (a warning is logged; an empty one counts as
unset), the file is resolved through symlinks and must be a regular,
non-world-writable file of at most 64 KiB, one trailing newline is removed, and
a file that cannot be used raises `SecretFileError` naming the setting and the
path — never a fallback, never the content. This is separate from
`SECRETS_BACKEND` / `SECRETS_DIR`, which choose where `get_secret()` reads
*connector* credentials; those never reached `SecurityConfig`. Other config
classes opt in by listing `FileSecretsMixin` before their settings base. See
[Security & Encryption](security.md).

`API_KEY_PER_KEY_PRINCIPAL` (default `true`) makes each configured API key
authenticate as `<class>:<first 12 hex characters of its SHA-256 digest>`
(`user-api:3fa9c0b1d2e4`) instead of one `user_id` per class, so conversation
history, quota buckets, MCP session owners and audit rows tell two keys apart.
`false` restores the shared `user-api` / `admin-api` / `job-service` /
`scoped-api` ids.

A `DATA_ENCRYPTION_KEYS` entry that is a passphrase shorter than 32 characters
logs an error in production (a warning elsewhere) naming its id, once per
`SecurityConfig` built; it never changes how the key derives. See
[Weak keys](security.md#weak-keys).

`METRICS_USERNAME` / `METRICS_PASSWORD` are a **scrape-only** credential: the
`/metrics` endpoint accepts them, compared in constant time, and no other route
consults them. Give Prometheus this pair rather than the admin credential — a
ServiceMonitor's `basicAuth` Secret is readable by the monitoring operator in
another namespace, and the admin pair would open `/admin` to whoever reads it.
The admin credential still opens `/metrics`, so existing scrapers keep working;
with `METRICS_PASSWORD` unset it is the only way in. An empty or blank
`METRICS_PASSWORD` is normalised to unset by a `mode="before"` validator — an
empty `SecretStr` would otherwise be a valid password the route accepts. Both
credentials share the admin lockout; see
[`GET /metrics`](../api/rest.md#get-metrics-prometheus-metrics).

The `AUTH_FAILURE_LIMIT_PER_MINUTE` budget throttles credential brute-force /
stuffing per source IP: rejected authentication attempts (counted on
`authfail:{ip}` over `RATE_LIMIT_WINDOW_SECONDS`) trip to `429` once the budget
is exhausted, while successful auth never touches the counter. See
[Failed-auth throttle](middleware.md#failed-auth-throttle).

`CROSS_ORIGIN_OPENER_POLICY` / `CROSS_ORIGIN_RESOURCE_POLICY` feed the
cross-origin isolation pair `SecurityHeadersMiddleware` emits next to the CSP
(OWASP Secure Headers). The defaults keep OAuth/SSO popups opened by the
console working and stop foreign origins loading API responses as no-cors
subresources; CORS-approved `fetch` calls from `ALLOW_ORIGINS` are unaffected.
See [SecurityHeadersMiddleware](middleware.md#securityheadersmiddleware).

!!! warning "Startup validation"
    `SecurityConfig` raises at construction if `AUTH_REQUIRED=true` without a
    `SECRET_KEY`, if `SECRET_KEY` is shorter than 32 characters, if `ADMIN_PASS`
    is an insecure default, or if `ALLOW_ORIGINS` contains `*` while
    `ADMIN_PASS` is set. In **production** (or any environment the framework
    cannot classify) it also refuses a credential that is still the template
    placeholder — `__CHANGE_ME__`, `changeme` and the like — in `SECRET_KEY`,
    `JWT_KEYS`, `JWT_SIGNING_KEY`, `API_KEYS_*`, `ADMIN_PASS*`,
    `METRICS_PASSWORD` or `DATA_ENCRYPTION_KEYS`; the error names the setting,
    never the value. Elsewhere it only logs a warning, so the
    `cp .env.example .env` quickstart keeps working. A failed validation of
    `SecurityConfig` never echoes its input, so a real credential next to a
    bad one does not reach the logs. In production a plaintext `ADMIN_PASS`
    shorter than 16 characters also **refuses to start** unless
    `ADMIN_PASS_HASHED` is set (it is compared with no key-derivation function,
    so length is its only defence); one of 16 or more starts and logs a single
    `ERROR` recommending the hash (`check_admin_password_posture`).
    Two further checks run later, in the app lifespan
    (`baselith.core.api.startup_checks`): production without `JWT_ISSUER`/`JWT_AUDIENCE`
    **refuses to start** when `AUTH_REQUIRED=true` (opt out with
    `BASELITH_ALLOW_UNBOUND_JWT=true`), and production with an empty
    `TRUSTED_HOSTS` **refuses to start** too (`UnvalidatedHostConfigError`) —
    there is no hostname the framework can infer, so the operator must name
    them, or set `BASELITH_ALLOW_UNVALIDATED_HOST=true` to accept the risk,
    which downgrades the abort to an ERROR log. See
    [Host header validation](../advanced/security.md#host-header-validation).

---

### Platform Config

`PlatformConfig` (`baselith/core/config/platform_tenant.py`) holds one setting:
which tenant's credentials may operate the deployment-wide surfaces (plugin
management and updates, the Backstage export, indexing, `GET /status`, the
compliance registers and the retention sweep). A credential bound to any other
tenant gets `403` there whatever its role.

```python
from baselith.core.auth.platform import is_platform_user, platform_tenant_id
from baselith.core.config.platform_tenant import get_platform_config

get_platform_config().platform_tenant_id   # "default"   (PLATFORM_TENANT_ID)
platform_tenant_id()                       # same, the accessor routes use
is_platform_user(user)                     # user.tenant_id == the platform tenant
```

```env
PLATFORM_TENANT_ID=default           # a dedicated id (e.g. platform) in a multi-tenant deployment
```

`default` (the unset value) is where API keys and tokens without a tenant claim
land, so single-tenant deployments are unaffected. The value is trimmed (a blank value means unset), must be at most 128
characters, and may not be a framework-reserved tenant (`system`): the last two
are startup errors. Scoped API keys are always bound to `default`, so with a
dedicated id they cannot hold a platform scope (`compliance:manage`, the
retention sweep): use an operator token carrying the platform tenant for those. Startup logs one warning when
`OIDC_TENANT_CLAIM` or `DB_RLS_ENABLED` marks the deployment multi-tenant while
the value is still `default`. See
[Platform tenant](../advanced/security.md#platform-tenant) and
[Platform-tenant dependencies](middleware.md#platform-tenant-dependencies).

---

### Runtime environment

Two helpers answer a single question — *is this deployment production?* — and
almost every fail-closed control in the framework reads the answer: plugin
signature enforcement, unsigned-A2A rejection, the A2A SSRF internal-host deny,
admin lockout when Redis is unreachable, the JWT `iss`/`aud` startup check, and
whether `/docs` is served anonymously.

The logic lives in `baselith/core/utils/runtime_env.py` and is deliberately
**stdlib-only**: `baselith.core.plugins.integrity` and `baselith.core.a2a.security` run on paths
that must not pull pydantic in through `baselith.core.config`'s package init, so each
used to carry its own hand-rolled copy of the check. `baselith/core/config/environment.py`
is now a thin re-export of that module, and the private copies are gone — the
three implementations can no longer drift apart.

```python
from baselith.core.config import get_runtime_environment, is_production_env

# Or, from a module that must stay free of the config package:
from baselith.core.utils.runtime_env import is_known_environment, is_production_env

get_runtime_environment()               # "production" when APP_ENV=prod
is_production_env()                     # True
is_known_environment("qa")              # True
is_known_environment("integration-eu")  # False → treated as production
```

`APP_ENV` wins over `ENVIRONMENT`; both are stripped and lowercased. With
neither set the value defaults to `development` — *unless*
`assume_production_when_undeclared()` was armed: `create_app()` calls it when
`AUTH_REQUIRED` is on but neither variable was declared (a shape that smells
like a forgotten prod env var), after which the undeclared environment
resolves to `production` and `is_production_env()` returns `True` for **every**
production gate — plugin signature enforcement, unsigned-A2A rejection, the
A2A SSRF deny, `/docs` off — not just the docs endpoints. A warning is logged
at startup, and declaring any known environment name always overrides the
flag. Production spellings are folded onto the canonical `production`; every
other known name is returned as declared:

| Declared value | `get_runtime_environment()` | `is_production_env()` |
| -------------- | --------------------------- | --------------------- |
| `production`, `prod`, `prd`, `live` | `production` | `True` |
| `development`, `develop`, `dev`, `local`, `localhost` | as declared | `False` |
| `test`, `testing`, `tests`, `ci` | as declared | `False` |
| `staging`, `stage`, `stg`, `qa`, `uat` | as declared | `False` |
| `sandbox`, `demo`, `preview` | as declared | `False` |
| `preprod`, `pre-production`, `pre-prod`, `nonprod`, `non-production`, `non-prod` | as declared | `False` |
| anything else | as declared | **`True`** (fail closed) |

!!! warning "`APP_ENV=prod` now activates production hardening"
    Matching the literal string `production` meant the most common spelling in
    the wild — `prod` — silently disabled every control listed above, *and*
    still counted as "an environment was declared", which also defeated the
    "smells like prod" fallback that hides `/docs`. A deployment running
    `APP_ENV=prod` (or `prd`/`live`) gets the hardened posture from this
    release on: sign your plugins, set `BASELITH_A2A_SHARED_SECRET`, and give
    JWTs an `iss`/`aud` binding *before* upgrading — with `AUTH_REQUIRED=true`
    the missing binding is a **refuse-to-start** condition, not a warning.

!!! danger "Unrecognised environment names fail closed"
    A name in neither list — `integration-eu`, `eu-west-1`, a typo — is treated
    as **production**. An environment the framework cannot classify gets the
    hardened posture rather than the permissive one.

**Migration.** If your deployment uses a custom environment name and is *not*
production, declare a known non-production name in `APP_ENV` (`staging`,
`test`, `development`, …) and move the custom label to
`DEPLOYMENT_ENVIRONMENT`, the `AppConfig` field that tags telemetry with the
OTel `deployment.environment` resource attribute. Keep `ENVIRONMENT` itself on
a known name too: `DEPLOYMENT_ENVIRONMENT` falls back to it, but so does the
hardening gate.

### Boolean environment flags {#boolean-environment-flags}

A few dozen on/off switches are read straight from the environment rather
than through a settings class: kill switches (`BASELITH_ORCHESTRATOR_GUARDRAILS`,
`BASELITH_INDIRECT_SCAN_TOOL_OUTPUT`), fail-closed opt-outs
(`BASELITH_ALLOW_UNSIGNED_IN_PROD`, `BASELITH_ALLOW_RLS_BYPASS`,
`BASELITH_A2A_ALLOW_UNAUTHENTICATED`), `API_V1_ENABLED` and similar. They are
parsed by one helper, `baselith.core.utils.env_flags.env_bool(name, default)`
(a handful in the LLM, memory and indirect-injection modules still carry an
equivalent parser of their own):

| Value (case-insensitive, whitespace ignored) | Result |
| --- | --- |
| `1`, `true`, `yes`, `on` | `True` |
| `0`, `false`, `no`, `off` | `False` |
| unset or empty | the flag's default |
| anything else | the flag's default, plus one `WARNING` naming the variable |

Each call site used to carry its own truthy set, so the same spelling meant
different things on different flags (`API_V1_ENABLED=on` unmounted `/v1`). A
few env reads keep their own parsing on purpose: tri-state values
(`DOCS_ENABLED`, `BASELITH_FLAG_<NAME>`), modes (`BASELITH_PLUGIN_PERMISSIONS`,
`BASELITH_WORKFLOW_VERSION_PINNING`) and `A2A_ALLOW_INTERNAL_ENDPOINTS`, where
an explicit value that is not truthy denies.

### Web concurrency and CPU thread pools

`baselith/core/config/concurrency.py` is stdlib-only, like the runtime-environment
helpers, because it runs before anything heavy is imported.
`set_web_concurrency(n)` records the server's process count in
`BASELITH_WEB_CONCURRENCY` (children inherit it), and `get_web_concurrency()`
reads it back — `1` when single-process — so a plugin can tell that
request-spanning state cannot live in its own memory.

`share_cpu_threads()` splits the CPUs between the workers' math thread pools.
torch, numpy and onnxruntime size their pool to every core the first time they
load, so N workers each running a model start N × cores threads on cores
threads' worth of CPU. With two or more workers (the larger of
`BASELITH_WEB_CONCURRENCY` and `WEB_CONCURRENCY`) it sets `OMP_NUM_THREADS`,
`MKL_NUM_THREADS` and `OPENBLAS_NUM_THREADS` (the `THREAD_POOL_ENV_VARS`
tuple) to `cpus // workers`, at least one, where `cpus` honours CPU affinity
and cgroup cpusets when the platform exposes them. It uses `setdefault`, so a
value the operator set always wins, and returns the per-worker count, or
`None` for a single-process run, which it leaves alone. It must run before
torch or numpy is imported: `backend.py` and `baselith run` call it at startup.

```python
from baselith.core.config.concurrency import set_web_concurrency, share_cpu_threads

set_web_concurrency(4)
share_cpu_threads()   # 2 on an 8-core host: OMP/MKL/OPENBLAS_NUM_THREADS=2
```

---

### Supermemory Config

Configuration for the [Supermemory](supermemory.md) intelligent memory layer.
All fields use the `SUPERMEMORY_` prefix. This factory uses `lru_cache`.

```python
from baselith.core.config import get_supermemory_config

config = get_supermemory_config()

print(config.enabled)        # False (default — opt-in)
print(config.api_key)        # SecretStr or None — use .get_secret_value()
print(config.base_url)       # None (uses Supermemory Cloud) or self-hosted URL
print(config.default_tag)      # "baselithcore_default"
print(config.search_limit)     # 5
print(config.min_score)        # 0.0
print(config.timeout_seconds)  # 10.0
print(config.max_retries)      # 2
```

**`.env` Variables**:

```env
SUPERMEMORY_ENABLED=true
SUPERMEMORY_API_KEY=sm_live_...          # From console.supermemory.ai
SUPERMEMORY_BASE_URL=                    # Leave empty for cloud; set for self-hosted
SUPERMEMORY_DEFAULT_TAG=myapp_default
SUPERMEMORY_SEARCH_LIMIT=8
SUPERMEMORY_MIN_SCORE=0.3
SUPERMEMORY_TIMEOUT_SECONDS=10.0         # Per-request timeout for SDK calls
SUPERMEMORY_MAX_RETRIES=2                # SDK retries for transient errors
```

!!! tip "Opt-in integration"
    `SUPERMEMORY_ENABLED` defaults to `false`. The `supermemory` SDK is only
    imported at provider instantiation time, so having the package installed
    does not affect startup until the provider is actually used.

---

### Memory Runtime Config

`MemoryRuntimeConfig` holds the runtime behaviour of the in-process agent
memory (`AgentMemory`). All fields use the `MEMORY_` prefix. The factory is
`lru_cache`d and lives in the module — it is **not** re-exported from
`baselith.core.config`.

```python
from baselith.core.config.memory import get_memory_runtime_config

config = get_memory_runtime_config()

print(config.persistence_enabled)           # True   (MEMORY_PERSISTENCE_ENABLED)
print(config.context_folding_enabled)       # False  (MEMORY_CONTEXT_FOLDING_ENABLED)
print(config.context_fold_threshold_chars)  # 2000   (MEMORY_CONTEXT_FOLD_THRESHOLD_CHARS)
```

**`.env` Variables**:

```env
MEMORY_PERSISTENCE_ENABLED=true           # Back agent memory with the vector store
MEMORY_CONTEXT_FOLDING_ENABLED=false      # LLM-summarize older turns instead of truncating
MEMORY_CONTEXT_FOLD_THRESHOLD_CHARS=2000  # Below this, the verbatim fast-path runs
```

!!! warning "Persistence off means every memory dies with the process"
    `MEMORY_PERSISTENCE_ENABLED` defaults to `true`: the memory managers built
    by `baselith/core/bootstrap/lazy_init.py` receive a `VectorMemoryProvider` over the
    configured vector store, so long-term memories survive a restart and are
    shared between workers. Set it `false` — or leave the provider unbuildable,
    which is a warning rather than a startup failure — and the long-term tier
    degrades to a bounded in-process deque searched by substring, losing
    everything on exit. The bootstrap logs the consequence by name
    (`memory_persistence_disabled` / `memory_persistence_unavailable`). Full
    behaviour: [Memory › Persistence at
    bootstrap](memory.md#persistence-at-bootstrap).

### Evaluation Config

`EvaluationConfig` (`baselith/core/config/evaluation.py`, `EVAL_` prefix) holds
the judge settings of the offline gates and the online evaluation of production
traffic (`EVAL_ONLINE_*`). Read it through `get_evaluation_config()` at use
time: the module-level `evaluation_config` is an import-time alias of the same
singleton, kept for existing importers.

```python
from baselith.core.config.evaluation import get_evaluation_config

config = get_evaluation_config()

print(config.online_enabled)       # False  (EVAL_ONLINE_ENABLED; needs EVAL_ENABLED too)
print(config.online_sample_rate)   # 0.05   (EVAL_ONLINE_SAMPLE_RATE)
print(config.online_judge_rate)    # 0.0    (EVAL_ONLINE_JUDGE_RATE: LLM judge off)
print(config.online_store)         # "none" (EVAL_ONLINE_STORE: none | memory | postgres)
print(config.online_fleet)         # True   (EVAL_ONLINE_FLEET: fleet-wide monitor when CACHE_BACKEND=redis)
print(config.online_webhook_tenant)  # "default" (EVAL_ONLINE_WEBHOOK_TENANT: who gets evaluation.* webhooks)
```

Every field is in the [generated reference](../getting-started/configuration.md#evaluation-configuration-eval_);
the behaviour is in [Evaluation › Online evaluation](evaluation.md#online-evaluation).

---

## Environment drift

Every settings class is declared with `extra="ignore"`. That is what lets one
process carry variables meant for another, and it is also why a misspelled
variable produces no error: `CORE_LOG_LEVL=DEBUG` is accepted, ignored, and the
operator sees the default with no hint why.

`baselith/core/config/drift.py` closes that gap by reporting *suspected typos* rather
than unknown variables. A name that closely resembles a declared setting without
matching one is almost always a mistake; a name that resembles nothing is
usually a variable read through `os.getenv`, so it stays silent. Precision is
the point — a check that cries wolf gets ignored.

```python
from baselith.core.config.drift import suspected_typos

suspected_typos({"CORE_LOG_LEVL": "DEBUG"})
# [EnvSuspect(name='CORE_LOG_LEVL', suggestion='CORE_LOG_LEVEL')]
```

The known names come from the live `BaseSettings` class tree, so a plugin that
declares its own settings is covered as soon as it is imported. Two families are
skipped because their suffix is chosen at runtime and no declared name exists to
compare against: `BASELITH_FLAG_<FLAG>` and `BASELITH_PROMPT_VARIANTS_<PROMPT>`.

Names another component owns are skipped too. A plugin `.env` exports keys in
its own namespace, and a plugin may write engine keys into the environment
itself; both can sit one prefix or one letter away from a core setting
(`ACME_PROJECT_PLANNER_ENABLE_TEST_CASES`, `SECRETS_KEY`) without being a
mistake. The plugin loader declares every key it exports, and a plugin that
writes a name itself declares it the same way:

```python
from baselith.core.config import register_owned_env

register_owned_env("SECRETS_KEY")
```

The application logs one warning per suspect at startup — never an exception, so
a false positive cannot stop a deployment — and the same report is available on
demand:

```bash
baselith config env
```

### What belongs in `.env.example`

The template is not the manual. It once carried an entry for nearly every
setting, so ~110 of its lines restated a default the code already had, and its
prose drifted out of step with the descriptions on the fields. Three kinds of
line survive there now:

- credentials the operator must supply (`__CHANGE_ME__`);
- values the template deliberately sets **away** from the code default — it is a
  profile as much as an example, and dropping those would silently change what
  `cp .env.example .env` produces;
- flags read straight from the environment rather than through a settings field,
  where a wrong value is a security incident (the `BASELITH_A2A_*` family, the
  SSRF and plugin-signature switches). Those have no `Field` to carry their
  description, so their prose stays in the template.

Everything else lives on the generated reference page. When a template entry is
removed, its documentation moves into the field's `description=` first — the
reference is generated from those, so prose deleted from the template without
that step would simply be lost.

### Keeping the surface honest

`scripts/check_config_surface.py` audits the three artefacts that describe the
same settings: the classes that bind the environment, the `.env.example`
template, and the generated reference page. It fails when a template entry binds
nothing, and when the reference page is stale.

```bash
python scripts/check_config_surface.py           # gate
python scripts/check_config_surface.py --write   # restamp the reference page
```

The gate reads the sources with `ast` rather than importing them: importing
`baselith.core.config` loads the repository `.env`, which would publish a developer's
local overrides as the shipped defaults.

It found real drift when introduced. `VISION_ANTHROPIC_API_KEY`,
`VOICE_ELEVENLABS_API_KEY`, `FINETUNE_OPENAI_API_KEY` and their neighbours were
documented but bound nothing: an explicit `alias=` **replaces** the class's
`env_prefix` instead of adding to it, so the prefixed names never reached the
field, and the fine-tuning credentials silently shared the chat provider's key.
Use `validation_alias=AliasChoices("PREFIXED_NAME", "BARE_NAME")` whenever a
field should answer to both.

A second guard, `tests/unit/core/config/test_env_binding_uniqueness.py`, walks
every `BaseSettings` class under `baselith/core/config/` and fails when a variable bound
by several classes carries more than one concrete default (a `None` default
defers to the class's own fallback and is not compared). Sharing a variable on
purpose is fine — a provider API key read by several integrations — as long as
the defaults agree. It was introduced after `CHAT_RESPONSE_CACHE_TTL` (bound by
both `AppConfig` and `ChatConfig`, now `AppConfig` only) and `CACHE_REDIS_URL`
(different hosts in `RedisCacheConfig` and `StorageConfig`, now both
`redis://localhost:6379/1`) had drifted.

### Settings that bind but do nothing

The reverse drift — a field that binds its variable while no code reads it —
passes that gate, because the setting is real to pydantic. Such fields are not
deleted: removing one changes nothing at runtime, but it hides the fact from a
deployment that still sets the variable. Their description
starts with **"Deprecated, no effect"** and names the setting that does the job
where one exists (for example `CORE_LOG_FORMAT` and `CORE_LOG_STRUCTURED` point
to `LOG_JSON`, `CHAT_MAX_HISTORY_LENGTH` to `CHAT_MEMORY_MAX_TURNS`). The
generated [reference](../getting-started/configuration.md) carries the same
wording.

## Validation

Pydantic v2 validates automatically at construction. BaselithCore uses
`pydantic_settings.BaseSettings` with `@field_validator` / `@model_validator`:

```python
from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class SecurityConfig(BaseSettings):
    model_config = SettingsConfigDict(case_sensitive=False, extra="ignore")

    secret_key: SecretStr | None = None
    auth_required: bool = True

    @model_validator(mode="after")
    def _warn_insecure_defaults(self) -> "SecurityConfig":
        if self.auth_required and not self.secret_key:
            raise ValueError("SECRET_KEY is required when AUTH_REQUIRED=true")
        return self
```

If configuration is invalid, the app won't start:

```text
pydantic_core.ValidationError: 1 validation error for SecurityConfig
  Value error, SECRET_KEY is required when AUTH_REQUIRED=true
```

Field bounds (`ge=`, `le=`) are enforced the same way, when the settings class
that declares them is built. Some encode a legal ceiling rather than a sanity
range: the NIS2 and DORA reporting deadlines accept nothing above their
statutory maximum (`INCIDENT_EARLY_WARNING_HOURS` ≤ 24,
`INCIDENT_NOTIFICATION_HOURS` ≤ 72, `DORA_INITIAL_NOTIFICATION_HOURS` ≤ 4,
`DORA_AWARENESS_CAP_HOURS` ≤ 24, `DORA_INTERMEDIATE_REPORT_HOURS` ≤ 72), so a
setting can bring a deadline forward and never push it out. See
[Security Incident Reporting](incidents.md#configuration).

---

## Secrets

Secrets are managed with `SecretStr` (and `Set[SecretStr]` for key
collections):

```python
from pydantic import SecretStr
from pydantic_settings import BaseSettings


class LLMConfig(BaseSettings):
    api_key: SecretStr | None = None
```

```python
config = get_llm_config()

# Not logged accidentally
print(config.api_key)  # SecretStr('**********') or None

# Explicit access to value
if config.api_key:
    actual_secret = config.api_key.get_secret_value()
```

---

## How It Works

### Configuration Loading Flow

```mermaid
sequenceDiagram
    participant App
    participant Factory
    participant Pydantic
    participant EnvFile

    App->>Factory: get_llm_config()
    Factory->>Factory: Check module-level singleton
    alt First Call
        Factory->>Pydantic: LLMConfig()
        Pydantic->>EnvFile: Read .env
        EnvFile-->>Pydantic: Variables
        Pydantic->>Pydantic: Validate types
        Pydantic-->>Factory: Config object
        Factory->>Factory: Cache instance
    else Cached
        Factory->>Factory: Return cached
    end
    Factory-->>App: LLMConfig instance
```

---

## Troubleshooting

### Error: `Value error` / required field missing

**Cause**: A required environment variable is unset (e.g. `SECRET_KEY` when
`AUTH_REQUIRED=true`).

**Solution**:

```bash
echo "SECRET_KEY=$(python -c 'import secrets; print(secrets.token_urlsafe(64))')" >> .env
```

---

### Error: invalid integer / type coercion

**Cause**: An environment variable has a non-numeric value for an integer
field (e.g. `PORT=localhost`).

**Solution**: set a valid value (`PORT=8000`).

---

### Issue: Configuration changes not reflected

**Cause**: Factories cache a singleton (module-level global, or `lru_cache`
for `get_supermemory_config`). Once accessed, the instance is reused.

**Solution** (development/testing): for `lru_cache`-backed factories you can
call `get_supermemory_config.cache_clear()`. For the module-level singleton
factories, reset the underlying global (or restart the process). In production,
configuration changes require an **app restart** — intentional for immutability.

---

## Testing

Mock configurations in tests by patching the factory:

```python
import pytest
from unittest.mock import patch
from baselith.core.config import LLMConfig


@pytest.fixture
def mock_llm_config():
    with patch("baselith.core.config.get_llm_config") as mock:
        mock.return_value = LLMConfig(provider="ollama", model="test-model")
        yield mock


def test_with_config(mock_llm_config):
    from baselith.core.config import get_llm_config
    config = get_llm_config()
    assert config.model == "test-model"
```

Or using environment variables with `monkeypatch`:

```python
def test_with_env(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "test-model")
    # Build a fresh config instance directly to bypass the cached singleton
    from baselith.core.config import LLMConfig
    config = LLMConfig()
    assert config.model == "test-model"
```

## Update announcements

`PluginUpdateConfig` gains `PLUGIN_UPDATE_INSTANCE_ID`, the identity of a
deployment for update announcements. Deployments that share one Redis or cache
directory set distinct values so they do not suppress each other's notices; it
falls back to the `APP_BASE_URL` host. With neither set the Redis key is
shared, and a warning is logged once when Redis is in use. See
[Plugin updates](plugin-updates.md).

## Upgrade instructions

`PluginUpdateConfig` also carries the two settings behind the upgrade
instructions served with the system update notice: `SYSTEM_INSTALL_METHOD`
(`helm`, `docker`, `pip`, `source` or `custom`; unset detects it, any other
value is ignored with a warning rather than failing the boot) and
`SYSTEM_UPGRADE_INSTRUCTIONS_FILE` (the operator's own markdown procedure for
method `custom`, with `{version}` and `{current}` filled in; an empty value
means unset). The framework
never runs an upgrade: see
[Plugin updates › Upgrade instructions](plugin-updates.md#upgrade-instructions).

## Plugin update trust

`PluginUpdateConfig.trust` (`PLUGIN_UPDATE_TRUST`) picks what makes a plugin
release trusted enough to be offered: `provenance` (the default — a GitHub
release created by the plugin repository's own release workflow, whose
manifest at the tagged commit agrees with it; nothing is downloaded) or
`signed` (the Ed25519-signed release, downloaded and verified against the
trusted publisher keys). Any other value is treated as `signed`, the stricter
mode, with a warning rather than a failed boot. See
[Plugin updates › Trust modes](plugin-updates.md#trust-modes).

## One-click plugin updates

`UpdateApplyConfig` (`baselith.core.config.plugin_update_apply`, prefix
`UPDATE_APPLY_`) holds the settings of host-side one-click plugin updates;
its kill switch `UPDATE_APPLY_ENABLED` is off by default.
`UPDATE_APPLY_APPROVAL_TTL_SECONDS` is the expiry of approval requests
created without their own window: a console that asks for a second approval
applies its own setting, and runs filed from the host's CLI are pre-approved.
`UPDATE_APPLY_MIN_FREE_MB` (default `512`, `0` turns it off) is the free disk
space below which the update
[pre-flight](plugin-updates.md#pre-flight) warns `disk_low`.
`UPDATE_APPLY_POLICY_TICK_SECONDS` (default `60`) is how often the updater
evaluates the [auto-apply policy](plugin-updates.md#auto-apply-the-policy-runner),
and `UPDATE_APPLY_POLICY_ESTIMATE_SECONDS` (default `300`) the run duration it
assumes for a subject with no successful run on record.
The same class holds the settings of a one-click core install on a git
checkout: `UPDATE_APPLY_CORE_ENABLED` (off by default, and it needs the kill
switch too), `UPDATE_APPLY_BACKUP_COMMAND` (an argv run without a shell before
every core install; none means `backup_unconfigured`),
`UPDATE_APPLY_BACKUP_TIMEOUT_SECONDS` (default `1800`, 10–14400),
`UPDATE_APPLY_IGNORED_PATHS` (checkout-relative POSIX paths whose tracked
changes do not make the tree dirty; an absolute path or a `.`/`..` segment is
refused), `UPDATE_APPLY_UPDATER_RESTART_COMMAND` (the argv that restarts the
updater itself after a core install, required for one; make it non-blocking,
`systemctl --no-block restart`) and `UPDATE_APPLY_FINALIZE_TIMEOUT_SECONDS`
(default `900`, 60–86400: how long a core run may stay `finalizing` before it
is closed by what the API serves). On a Docker Compose stack
`UPDATE_APPLY_CORE_DRIVER=compose` selects the compose driver, configured by
`UPDATE_APPLY_COMPOSE_PROJECT`, `UPDATE_APPLY_COMPOSE_PROJECT_DIR`,
`UPDATE_APPLY_COMPOSE_FILES` (relative to the project directory, or
absolute) and `UPDATE_APPLY_COMPOSE_OVERRIDE` (absolute paths), `UPDATE_APPLY_COMPOSE_IMAGE` (a repository without tag or digest),
`UPDATE_APPLY_COMPOSE_SERVICES` (default `api,worker`),
`UPDATE_APPLY_COMPOSE_UPDATER_SERVICE`, `UPDATE_APPLY_COMPOSE_MIGRATE_SERVICE`
(default `api`) and the pull and `up` timeouts; see
[Plugin updates › Core updates on a Docker Compose stack](plugin-updates.md#core-updates-on-a-docker-compose-stack).
The list settings take a JSON array or a
comma-separated list, like `UPDATE_APPLY_RESTART_COMMAND`.
Settings that fail to load leave the update checker running with one-click
updates off. See
[Plugin updates › One-click update: settings and run store](plugin-updates.md#one-click-update-settings-and-run-store).

## Inference services settings

`baselith.core.config.inference` holds the settings of the embedding, rerank and Qdrant
services: `BASELITH_EMBEDDING_*`, `BASELITH_RERANK_*` and `BASELITH_QDRANT_*`.
`remote` (Hugging Face TEI) is the default backend; `local` is a development
opt-in. The Qdrant URL and key also bind from the unprefixed `QDRANT_URL` /
`QDRANT_API_KEY` that every deploy file already sets for the vector store
(`AliasChoices`; the prefixed name wins when both are set). The embedding and
rerank clients carry four hardening knobs each — `MAX_TOTAL_SECONDS`,
`MAX_RESPONSE_BYTES`, `RETRY_RATE_LIMITED`, `ALLOW_INSECURE_KEY`. Calling a
model server that is not TEI, such as a customer's own GPUs, uses `API`
(embedding `tei` | `openai`; rerank `tei` | `cohere` | `nim`), `PATH`, the
embedding `QUERY_PREFIX` / `DOCUMENT_PREFIX`, `TRUNCATE_PROMPT_TOKENS` (vLLM
only: `-1` cuts an over-long input to the model's maximum, as TEI does), and
`CA_BUNDLE` / `CLIENT_CERT` / `CLIENT_KEY` for a private CA or mutual TLS. See
[Inference Services](../advanced/inference-services.md).

### Voice: OpenAI-compatible sidecars

`VoiceConfig` (`VOICE_`) gained an `openai_compatible` provider: `VOICE_STT_BASE_URL` and
`VOICE_TTS_BASE_URL` (API roots including `/v1`), `VOICE_COMPAT_API_KEY`, `VOICE_STT_MODEL`,
`VOICE_TTS_MODEL`, `VOICE_TTS_VOICE`, the caps `VOICE_MAX_AUDIO_BYTES`, `VOICE_MAX_RESPONSE_BYTES`,
`VOICE_MAX_TTS_CHARS`, `VOICE_TIMEOUT_SECONDS`, and `VOICE_ALLOW_INTERNAL_ENDPOINTS` (default `false`;
sidecars on private addresses need it). The default `Permissions-Policy` now allows the microphone for the own
origin (`microphone=(self)`). See [Services: Voice](services.md#voice-service).

### Voice: native ElevenLabs

`VoiceConfig` (`VOICE_`) serves `VOICE_PROVIDER=elevenlabs` natively (text-to-speech **and** Scribe
speech-to-text, plus the account's voice list). New: `VOICE_ELEVENLABS_BASE_URL` (https only, default
`https://api.elevenlabs.io`; the egress guard allows that host alone and follows no redirect),
`VOICE_ELEVENLABS_TTS_MODEL` (default `eleven_flash_v2_5`; the old `VOICE_ELEVENLABS_MODEL_ID` still binds),
`VOICE_ELEVENLABS_STT_MODEL` (`scribe_v2`), `VOICE_ELEVENLABS_VOICE_ID`, `VOICE_ELEVENLABS_OUTPUT_FORMAT`
(MP3 only; a streamed synthesis names its own format per call), `VOICE_ELEVENLABS_STYLE` and `VOICE_ELEVENLABS_RETRIES`. The key stays `VOICE_ELEVENLABS_API_KEY`
(`SecretStr`). An unknown `VOICE_PROVIDER` is refused. See [Services: Voice](services.md#elevenlabs-native-provider).
