---
title: Upgrade Notes
description: Behaviour changes an operator must know before upgrading
---
<!-- markdownlint-disable MD046 -->

The generated [CHANGELOG](https://github.com/baselithcore/baselithcore/blob/main/CHANGELOG.md)
lists *what* changed, commit by commit. This page lists the changes that alter
how a **running deployment behaves** — a default that flipped, a call that now
refuses, a signature that moved. Read it before rolling a release forward.

For the policy that governs when a change is allowed to appear here at all, see
[Versioning & Deprecation](versioning-and-deprecation.md). For the v0.3.x →
v0.4.0 module moves, see the [Migration Guide](migration-guide.md).

---

## Work carries the identity it was started under

**What changes.** `baselith.core.auth` exports `AgentPrincipal`, `current_principal`,
`bind_principal`, `reset_principal` and `principal_from_user`: who acts, through which
client and with which granted scopes (see [The agent principal](../core-modules/auth.md#the-agent-principal)).
It is bound by the HTTP and MCP gates, carried in a queued job's metadata, recorded with a
durable run and bound again when it resumes, and a verified A2A peer becomes its client.

**What you will see.**

- A `tool.invoke` / `tool.blocked` audit record gains `details.client_id` (and, for a
  delegation, `details.delegated` and `details.on_behalf_of`); its `user_id` comes from the
  principal when no request bound one (a queued job, a resumed run). `ToolHookEvent` gains
  `user_id` and `client_id`; an approval request gains `requested_by` and its description
  names the user and the client. Every one of these is absent when nothing is bound, and a
  hook that does not read them is unaffected.
- A job enqueued under a principal carries `meta["principal"]`. It is not `user_id`: that key
  rebinds the user context, which decides where a `personal` plugin keeps its data. A caller's
  own `meta` cannot replace it, a record the worker cannot read binds a principal that holds
  nothing, and a dead-lettered job keeps it, so a replay runs under it again.
- A durable run started under a delegation resumes under it: it no longer finishes with the
  owner's whole authority after a restart. A run recorded before this, or started with
  nothing bound, resumes as it did; a record that cannot be read, or that names another
  tenant than the checkpoint's, resumes as a principal that holds nothing.
- `baselith.core.context` is now a recorded **stable** module in the [stability
  tiers](api-stability.md); nothing about its behaviour changes.

**What does not change.** The core makes no authorization decision on the principal: it is
evidence, and a consumer that enforces scopes reads it.
A per-tool required scope, a per-client rate limit and per-peer grants stay for a later
release and will be announced here first.

## A crew result says whether the manager reviewed a task

`TaskResult` gains `reviewed: bool | None`. In the hierarchical process it is `True` when the
manager judged the output and `False` when the review could not be obtained or read (the
manager failed, or answered something that is not the expected JSON) and the task was
approved by default. Nothing else changes: the review stays fail-open, `review` still reads
`"approved"` in that case, and the field is `None` outside the hierarchical process.

## Crews: the hand-off default becomes `protected` in 2.0

**Nothing changes in this release.** A crew still pastes each task's output into the
next task's prompt unchanged, and a group-chat moderator still reads the transcript
unchanged. From `2.0` the default is `protected`: each output is cut to the
tool-output budget (8000 characters unless `BASELITH_TOOL_OUTPUT_MAX_CHARS` says
otherwise, keeping the head and the tail), scanned, and wrapped in the
untrusted-content envelope that marks it as data. A task that relied on receiving a
long output whole would receive its head and tail.

A process that never chose logs one warning, and raises one `DeprecationWarning`,
the first time a hand-off is resolved from the unset setting. To keep today's
behaviour when the default moves, or to remove the warning now, choose:

```bash
ORCHESTRATOR_CREW_HANDOFF=raw        # the behaviour of every release so far
ORCHESTRATOR_CREW_HANDOFF=protected  # the behaviour of 2.0, available now
```

One crew chooses for itself with `Crew(..., handoff=RAW_HANDOFF)` and one moderator
with `LLMManagerSelector(..., handoff=RAW_HANDOFF)`; an argument always wins over the
setting. Under `protected` an output that is cut is logged
(`handoff_output_truncated`, with the source and the sizes), so a deployment can find
the crews a smaller budget would affect before the default moves.

**Durable crews.** A step of a durable crew is keyed by a hash of its prompt, so a
crew that resumed under a different hand-off than it started under used to run every
task after the first one again, tool effects included. A durable crew now records the
mode it starts under, as a step of its own (category `crew_handoff`, before its first
task), and resumes under it, so changing the setting, or the default moving in 2.0,
never changes a run in flight. A run recorded before this release has no such step; it
keeps the behaviour it had: the setting if an operator set one (changing an explicit
setting by hand with such a run in flight still re-runs the tasks after its first), and
`raw` otherwise. A crew given a `handoff=` argument is never recorded: the argument is
the developer's decision. A parallel crew hands nothing over and records nothing.

## The AP2 payment chain has its own package

`baselith.core.world_model` held two unrelated things: a predictive simulation, and
the signed-mandate payment chain (`mandates`, `mandate_conditions`, `payments`,
`delegated`, `replay_guard`). The chain is now [`baselith.core.ap2`](../core-modules/ap2.md),
a `beta` package of its own, so a protocol with money behind it no longer shares a
compatibility promise with a research sketch.

**Nothing has to change.** Every module path under `baselith.core.world_model` and every
name `baselith.core.world_model` exported still imports, and is the same object as the
one in `baselith.core.ap2`, so `isinstance` checks and the process-wide replay guard are
shared. New code should import from `baselith.core.ap2`. The old paths are
re-exports, so a test that patches a name through one (`mock.patch(
"baselith.core.world_model.payments.<name>")`) no longer reaches the code that
uses it: patch `baselith.core.ap2.payments.<name>` instead. Private names and
imported helpers that were never part of a module's public surface are not
re-exported. The logger names of those modules
changed with their module path (`baselith.core.ap2.payments`), which matters only to a
logging configuration that targets them by name.

## Crews can protect the hand-off between tasks

A crew pastes each task's output into the next task's prompt, and a group-chat moderator
reads the transcript. The default behaviour is unchanged (see the entry above for
when that changes). Set
`ORCHESTRATOR_CREW_HANDOFF=protected` to bound those outputs, scan them and wrap them in
the untrusted-content envelope for every crew and moderator in the deployment (a crew's
`handoff=` argument always wins). Check on your own model that a downstream task still
follows its description when the previous output is marked as data before you switch a
planner-and-executor crew over. `ORCHESTRATOR_CREW_HANDOFF=strict` also withholds each
paragraph the scan flags as an instruction to the model; a legitimate paragraph that
quotes an injection phrase is withheld too, so try it on your own traffic first. A durable crew started before the entry above
resumed after an explicit setting changes replays its first task and runs the rest again; one started after it keeps its mode.

## Skills generated by `skill_evolution` need three sections

`SkillProposer` now drops a generated skill whose body lacks a clarification, a
rationalizations or a verification section, and revises an existing skill within bounds
instead of replacing it with a fresh document. Pass
`SkillProposer(require_sections=False)` for the previous acceptance rule. The declarative
loader only logs a warning for a hand-written skill that lacks them; it still loads it.

---

## 1.0: one top-level package

The `baselith-core` wheel now installs a single top-level package, `baselith`.
`core.*` is `baselith.core.*` and `plugins.*` is `baselith.plugins.*`; the
facade (`from baselith import Agent`) is unchanged. A project with its own
`core` package (a Django app, typically) can now install the framework.

**What can break:**

- Deep imports. Rewrite them with the codemod (`--no-move` on your own
  project), or install `baselith-core-compat` while you migrate.
- Jobs queued by 0.x. Their function paths name the old modules, and the
  dead-letter replay allowlist now defaults to `baselith.core.,baselith.plugins.`.
  Drain the queues before upgrading.
- Log filters, dashboards and alerts keyed on the old logger names.
- Third-party plugins written for 0.x. They need the compat package or a 1.0
  release that declares `min_core_version: 1.0.0`.
- Container paths (`/app/baselith/core`), volume mounts of the repository's
  plugins, a custom `alembic.ini`, and direct `python -m` calls to framework
  modules.

The full procedure, with the codemod, the compat package and the operator
checklist, is in [Migrating to 1.0](migrating-to-1-0.md).

### The `agents` and `goals` shims are gone

`core.agents` and `core.goals` were deprecated in 0.39 with removal announced
for 1.0, and every import has warned since. They are removed: neither
`baselith.core.agents` / `baselith.core.goals` nor, through
`baselith-core-compat`, `core.agents` / `core.goals` resolves any more.

| Removed | Import instead |
| --- | --- |
| `core.agents.BrowserAgent`, `core.agents.browser_agent`, `browser_tools`, `browser_types` | `baselith.plugins.browser_agent` |
| `core.agents.CodingAgent`, `core.agents.coding`, `coding_tools` | `baselith.plugins.coding_agent` |
| `core.goals.Goal`, `GoalStatus`, `GoalTracker` | `baselith.plugins.goals` |

The classes are the same objects the shims re-exported, so the import is the
only change. The other three frozen shims (`doc_sources`, `routers`,
`scraper`) stay, still `deprecated`, with no removal date announced.

### Consent records are tenant-scoped

The consent log was keyed by subject id alone, so two tenants sharing a
subject id shared its consent chain, and its DSR export and erasure. Records
now carry `tenant_id`; reads, withdrawals, exports and erasures see only the
current tenant. Records written before the upgrade belong to the `default`
tenant. A deployment that recorded consent for other tenants before the
upgrade finds those records under `default`; re-record them, or re-file them
with `subject_key(subject_id, tenant_id)` in a custom `ConsentStore`. Subject
ids with control characters are refused.

### Overdue deprecations are removed

Two APIs announced for removal in 0.41.0 outlived their date; 1.0 removes
them:

- `InputGuard.validate_async()`: use the orchestrator's `guard_input_async`,
  or `InputGuard.classify()` for an LLM verdict.
- `baselith.core.services.evaluation` (its `EvaluationService` alias and
  `get_evaluation_service()`): use `baselith.core.evaluation.EvaluationService`
  and `baselith.core.evaluation.metrics.FaithfulnessEvaluator` /
  `AnswerRelevancyEvaluator`.

### Settings built in code honour aliased fields set by name

`VoiceConfig(openai_api_key=...)`, `WebhookConfig(allow_internal=...)` and every
other keyword named after an aliased field used to be dropped without an error:
the instance silently took the environment's value (or the default) instead.
They are now applied, and they win over the environment. Code that passed such
a keyword and relied, unknowingly, on the environment value will now get the
value it passed. Environment variables are unchanged: no new names bind. See
[Configuration › Building a settings object in code](../core-modules/config.md#settings-in-code).

### Deprecations announced in 1.0 (removed in 2.0)

Both keep working through 1.x; both name their removal version when used.

- **`baselith.core.webhooks.ssrf`** — `validate_webhook_url()`,
  `resolve_pinned_target(url, allow_internal=...)` and `WebhookSSRFError`, also
  re-exported by `baselith.core.webhooks`. No framework module uses them any
  more; the two functions warn (`DeprecationWarning`) on every call. Import
  from `baselith.core.security.ssrf` instead:
  `assert_url_safe(url, SsrfPolicy(allow_internal=x))`,
  `resolve_pinned_target(url, SsrfPolicy(allow_internal=x))` and `SsrfError`.
  `WebhookSSRFError` is the same class as `SsrfError` (so existing `except`
  clauses keep working) and cannot warn — search for the name. See
  [Security › Deprecated shims](../core-modules/security.md#deprecated-shims).
- **`BASELITH_PLUGIN_ENV_LEGACY_DENYLIST`** — the opt-out that exports a plugin
  `.env`'s out-of-namespace keys to `os.environ`. Setting it now logs a
  deprecation warning naming 2.0, once per process; from 2.0 it is ignored.
  Rename each key the plugin-env warnings list into the plugin namespace, or
  declare it in the manifest's `environment_variables`. See
  [Plugins › Plugin-specific environment variables](../core-modules/plugins.md#plugin-specific-environment-variables-env).

---

## Security postures that are now fail-closed

### MCP tokens are bound to the MCP resource (RFC 8707)

A bearer token whose `aud` claim is neither this MCP endpoint's URL nor its bare
origin is **rejected** (`401`, JSON-RPC `-32001`). A token carrying no `aud` at
all is rejected the same way. API keys are exempt — they have no issuer and no
audience to bind.

| Setting | Default | Effect |
|---|---|---|
| `MCP_REQUIRE_TOKEN_AUDIENCE` | unset | Resolves **at request time**: enforced in production, off elsewhere. `false` stands the whole check down. |
| `MCP_RESOURCE_URL` | `""` | Pins the canonical resource identifier. Unset, it is derived from `request.base_url` — i.e. from the `Host` header. |

**What can break:** `JWT_AUDIENCE` is pinned once per deployment, so the outcome
is binary. If your tokens carry an audience that is not the MCP resource URL,
*every* token mismatches and the endpoint becomes unreachable. Before upgrading a
production deployment, either request the MCP resource URL via the RFC 8707
`resource` parameter when obtaining tokens, or set `MCP_RESOURCE_URL` to the
audience your tokens already carry. `MCP_REQUIRE_TOKEN_AUDIENCE=false` is the
lever if you cannot reissue today.

See [MCP › Audience binding](../core-modules/mcp.md#audience-binding).

### Plugin admission gates refuse instead of warning

`BASELITH_ENFORCE_PLUGIN_COMPAT` and `BASELITH_ENFORCE_PLUGIN_CONFIG` are now
**on by default**. A plugin whose declared `min_core_version` /
`max_core_version` / `plugin_dependencies` are unsatisfied, or whose config
violates its own declared JSON Schema, is **skipped** rather than loaded with a
warning. Both variables survive only as explicit downgrade flags:
`false`/`0`/`no`/`off` restores warn-only while a manifest is corrected.

**What can break:** `plugin_dependencies` are part of the compat gate, so
**disabling a plugin now disables its dependents**. Turning `browser_agent` off
in `configs/plugins.yaml` skips every plugin that declares it as a dependency, where it
previously logged a warning and loaded anyway. Either disable the dependents explicitly, or set the
downgrade flag for the duration.

See [Plugin System › Load-time Admission Gates](../core-modules/plugins.md#load-time-admission-gates).

### A manifest that is present but invalid is refused

The manifest schema is now `extra="forbid"`. An unknown key fails validation with
a did-you-mean hint, and the plugin is refused **in every environment**. A plugin
with *no* manifest at all still loads — that is the documented legacy shape.

The previous behaviour loaded a broken-manifest plugin with no declared
`permissions`, no `min_core_version` and no declared `environment_variables` —
strictly *more* authority than its author asked for, granted because of a typo.

See [Packaging › Manifest Fields](../plugins/packaging.md#manifest-fields).

### An approval decision must name an authenticated approver

`record_approval_decision(..., approver=None)` now raises `ValueError`, resolved
**before** the checkpoint store is touched. Pass an `ApprovalPrincipal` built
from the authenticated identity on an HTTP surface, or a bare reviewer id for an
in-process caller (recorded as `auth_method="programmatic"`). Every decision now
also emits an `AuditEventType.APPROVAL_DECISION` audit event.

See [Orchestration › Durable human-in-the-loop approvals](../core-modules/orchestration.md#durable-human-in-the-loop-approvals-pause-decide-resume).

### `AUDIT_CHAIN_REQUIRE_KEY=true` makes a bad audit config a boot failure

Setting it asks for a *tamper-evident* trail, and "boots fine, audit silently
off" is the one outcome that setting exists to prevent. With it on, an absent
`AUDIT_CHAIN_HMAC_KEY` — or any audit configuration that will not validate —
raises `AuditChainKeyError` out of `configure_audit_logging()` /
`start_audit_trail()` and stops startup. Every other audit misconfiguration still
degrades to a logged warning.

Leaving it off keeps the previous behaviour, with one loud startup warning when a
chained sink opens unkeyed.

See [Audit Trail › Tamper evidence](../core-modules/audit-trail.md#tamper-evidence).

### The indirect-injection scan of tool output is on by default

`BASELITH_INDIRECT_SCAN_TOOL_OUTPUT` changed from an opt-in to a **kill switch**.
Every tool observation is scanned and sanitized before it re-enters the context
window unless the variable is set to `0`/`false`/`no`/`off`.

Tool observations are additionally wrapped in the
[untrusted-output envelope](../core-modules/orchestration.md#untrusted-output-envelope),
and the matching system-prompt sentence (`UNTRUSTED_OUTPUT_SYSTEM_RULE`) is
appended once when an agent has tools.

!!! danger "`wrap_untrusted` is not idempotent"
    If you wrap observations yourself, call it at **exactly one seam**. There is
    deliberately no "already wrapped, return unchanged" shortcut — that shortcut
    let a crafted payload place text outside every envelope under a forged `tool=`
    attribute. Double-wrapping is the safe outcome, so calling it twice nests.

### Retrieved documents and recalled memories are enveloped

The built-in RAG handlers (`qa_docs`, streaming and not) now scan every
retrieved chunk and wrap it in the untrusted envelope, and `RAG_SYSTEM_PROMPT`
says the context is data, not instructions. `context["memory_context"]` is now
one enveloped, scanned bullet list instead of plain `- …` lines. Code that
parsed either string must strip the envelope (`unwrap_untrusted`) first; see
[Orchestration › Streaming pipeline](../core-modules/orchestration.md#streaming-pipeline).
MCP results now scan **every** text part, not only a lone text item.

### A standalone `Agent` refuses declared-destructive tools and has a budget

Outside an orchestrated request, a typed `Agent` (and so a `Crew`) now refuses
a tool explicitly declared `category="destructive"` unless it was given an
`autonomy_policy`; plain callables, tools left at the default category and
connector actions left at their default category run as before, and an `Agent`
built inside an orchestrated request (by a plugin handler) is not guarded.
Pass `autonomy_policy=None` to restore the old behaviour. A standalone run now
binds a default `LoopBudget` (the orchestrator's dollar, token and wall-clock
caps) when none is ambient; `GroupChat` and a swarm `Colony.execute_batch` bind
one **shared** budget whose iteration and tool-call counters are lifted, since
every participant's ticks land on it. Pass `loop_limits=None` (`budget=None`
for `GroupChat`) to opt out. Tools whose schema fits the strict dialect are
sent with `strict=True`. Details:
[Agent › Safe defaults for a standalone run](../core-modules/agent.md#safe-defaults-for-a-standalone-run).

### Replayed conversation history is enveloped

The prior turns the RAG prompt replays (`history_text`, rendered by
`build_rag_user_prompt`) and `context["recent_history"]` are now scanned and
sealed in one `<untrusted_tool_output tool="conversation_history">` envelope
(`render_history_context`), and `RAG_CONTEXT_IS_DATA_RULE` names the
conversation as data. Code that parsed `recent_history` must strip the
envelope (`unwrap_untrusted`) first, and must not wrap it again. See
[Orchestration › Streaming pipeline](../core-modules/orchestration.md#streaming-pipeline).

### MCP `structuredContent` is scanned

`MCPClient.call_tool()` now scans every string leaf (and key) of a tool's
`structuredContent` under the same `BASELITH_SANITIZE_EXTERNAL_CONTENT` policy
as text parts; non-string values and the object's shape are unchanged. A
payload deeper than 32 levels or wider than 10 000 containers has its
remainder scanned for detection as one block; when that is flagged under the
sanitize policy its strings are sanitized in place without recursion, and the
shape is never changed. A sanitized key that would collide with an existing
key keeps its original text, so no value is dropped. See
[MCP](../core-modules/mcp.md).

### A `Crew` run shares one crew-wide budget

With no ambient budget, `Crew.run()` now binds one shared `LoopBudget` for the
whole run (`shared_loop_limits()`: the orchestrator's dollar, token and
wall-clock caps, counters lifted), so a crew can no longer spend the default
cap once **per task**. A breach aborts the crew with `BudgetExceededError`.
`Crew(loop_limits=None)` restores the per-task default; an explicit
`LoopLimits` replaces the caps. An agent's own explicit `loop_limits` (e.g.
`LoopLimits(budget_usd=0.05)`) are still enforced for its task — and under any
ambient budget (group chat, swarm batch, orchestrated request) — through a
nested child budget that also charges the enclosing one, once. See
[Agent › Multi-agent crews](../core-modules/agent.md#multi-agent-crews-crew-task).

### Async agent runs report `retrying` between attempts

`run_agent_task` is enqueued with RQ retries (`TASK_QUEUE_DEFAULT_RETRY_COUNT`,
default `3`). An attempt that fails while retries remain now records the
non-terminal status `retrying` and emits no webhook; only the final attempt
marks `failed` and emits `agent.failed`. A poller must stop on `completed`,
`failed` or `cancelled` only. See
[Task Queue › Async Agent Runs](../core-modules/task-queue.md#async-agent-runs-agentasync).

### MCP stdio servers launch only from what the operator allows

The MCP client now treats every server it launches as untrusted. A stdio
server that started under 0.x will most likely **not start** after the upgrade
until you opt in:

| Setting | Default | Effect |
|---|---|---|
| `MCP_STDIO_ALLOWED_DIRS` | `""` | Absolute directories a `python`/`node`/`deno`/`bun`/`uv` server script must live in. Empty: no script runs. |
| `MCP_STDIO_TRUSTED_BIN_DIRS` | system dirs + active venv | Where a command name is resolved. `PATH` is never consulted. |
| `MCP_STDIO_ALLOWED_MODULES` | `""` | Modules `python -m` may run. Empty: `-m` is refused. |
| `MCP_ALLOW_PACKAGE_RUNNERS` | `false` | `npx`, `uvx`, `bunx` and friends, even when listed in `MCP_ALLOWED_COMMANDS`. |
| `MCP_STDIO_ENV_PASSTHROUGH` | `""` | Extra parent variables a server may inherit (a trailing `*` matches a prefix). |
| `MCP_STDIO_ALLOWED_ENV_KEYS` | `""` | Loader variables (`PATH`, `LD_*`, `PYTHON*`, `NODE_*`, proxies) a spec's `env` may set. |

**What can break:**

- A server run through an interpreter (`python server.py`, `node index.js`)
  is refused until its directory is in `MCP_STDIO_ALLOWED_DIRS`; inline code
  (`python -c`, `node -e`) and remote scripts are refused for good.
- Shells and exec-wrappers (`sh`, `bash`, `env`, `xargs`, ...) are refused
  whatever `MCP_ALLOWED_COMMANDS` says, and allowlist names now match exactly:
  list `python3.12` to allow `python3.12`.
- The server no longer inherits the parent environment. Only a short built-in
  list (`PATH`, `HOME`, locale, temp and time-zone variables) passes; a server
  that read an API key from the inherited environment must get it through its
  spec's `env` or `MCP_STDIO_ENV_PASSTHROUGH`.
- Server-initiated requests (`sampling/createMessage`, `elicitation/create`,
  `roots/list`) are answered with a JSON-RPC error unless the `MCPClient` was
  given an `input_provider`.

See [MCP](../core-modules/mcp.md).

### The MCP client refuses compressed responses

The HTTP transport and `OAuthClient` send `Accept-Encoding: identity`, and a
response with any other `Content-Encoding` fails with `MCPTransportError`
before its body is read: the body caps count uncompressed bytes, and a
compressed body would be inflated in memory before any cap could see it.
`MCP_CLIENT_MAX_RESPONSE_BYTES` (4 MiB), `MCP_CLIENT_TOTAL_DEADLINE_SECONDS`
(60) and a bounded `tools/list` pagination apply to every server.

**What can break:** a remote MCP or OAuth server that compresses regardless of
`Accept-Encoding`, or a tool listing past `MCP_CLIENT_MAX_PAGES` /
`MCP_CLIENT_MAX_ITEMS`. `baselith.core.mcp.bounded_http.check_declared_length`
is now `check_response_headers`.

### Other capped HTTP readers refuse brotli and zstd

The connector client, the plugin-update source, the inference HTTP client,
the voice providers and the `web_scraper` / `document_sources` fetchers read
bodies through `baselith.core.security.bounded_body`: they send
`Accept-Encoding: gzip, deflate`, inflate gzip/deflate under their size cap
(a compressed body used to be expanded whole before the cap saw it), and
refuse any other `Content-Encoding` before reading the body.

**What can break:** a server that answers with `br` or `zstd` regardless of
`Accept-Encoding` — the call now fails (`ConnectorError`, `SourceError`,
`InferenceError`, `VoiceUpstreamError`, `FetchError` 415, or a skipped page)
instead of succeeding.

---

### Vector point ids are tenant-scoped

A chunk's point id used to be derived from the document id and the chunk
position only. The id is the point's primary key, and an upsert on an existing id
replaces the stored payload, tenant included, so two tenants that used the same
document id (a file name, an id a client chose) wrote over each other's chunks,
and the later writer then owned them.

The id now includes the tenant for every tenant other than `default`. The
`default` tenant keeps the original derivation byte for byte, so a single-tenant
deployment is unaffected and re-indexing lands on the points it already has.

**What changes for a multi-tenant deployment:** chunks indexed before the upgrade
keep their old ids. Re-indexing such a document writes a second copy under the
new ids; delete the document first (`VectorStoreService.delete_document`, or
`DELETE /knowledge/documents/{id}`), which removes both, and index it again.
Documents that were never indexed under the same id by two tenants lost nothing
and can simply be left alone.

---

## Supply chain

### Hash surface V5 — the plugin manifest is now signed

`CURRENT_HASH_SURFACE` is `V5_MANIFEST`. The digest now covers a canonical
projection of the manifest, so `permissions` (egress, tools, secrets),
`python_dependencies`, `min_core_version`, `name` and `entry_point` all move the
hash. Injecting `integrity_sha256` / `signature_ed25519` /
`hash_surface_version` after computing the digest still works — those three keys
are excluded from the projection — and comments, key order and YAML-vs-JSON
spelling remain free.

**What to do:** re-sign every plugin
(`python scripts/sign_changed_plugins.py --all`, or `baselith plugin sign <path>`
per tree). Every signed tree under `plugins/` now declares
`hash_surface_version: 5` — the nine official plugins the typing gate covers,
plus the `example-plugin` authoring reference. Editing a manifest key is now a
re-signing event, exactly like `npm run build`.

A pre-V5 signature still verifies **outside** strict mode, with a warning naming
what it does not cover. Under `BASELITH_REQUIRE_SIGNED_PLUGINS=true` it is
refused.

!!! danger "Signature enforcement alone does not close the manifest gap"
    `BASELITH_REQUIRE_PLUGIN_SIGNATURES=true` without
    `BASELITH_REQUIRE_SIGNED_PLUGINS=true` still accepts a V4-era signature — and
    a V4 signature says nothing about `permissions:`. Re-sign at V5, or enable
    both.

See [Packaging › Hash surface generations](../plugins/packaging.md#hash-surface-generations).

### Trust store: key identity, expiry and revocation

`BASELITH_PLUGIN_TRUST_STORE` points at a JSON file of
`{key_id, public_key_hex, not_after, revoked}` entries, merged with the legacy
`BASELITH_PLUGIN_TRUST_ROOTS`. A store entry for the same key **wins**, so
revoking a key takes effect even while it is still listed in the env var. A
missing, unreadable or malformed store yields no keys at all — which, with
signature enforcement on, refuses every plugin.

See [Security › Plugin trust store](security.md#plugin-trust-store).

---

## API and signature changes

### A durable approval covers the call it was requested for

A recorded approval used to match on tool name and category alone, and nothing
consumed it, so after a reviewer approved `deploy` for one set of arguments
every later `deploy` call in the same run went through, whatever its
arguments. The pause now records the SHA-256 of the call's canonicalised
arguments (`args_digest`) and a decision matches only that digest; earlier
decisions are carried forward (`pending_approval["decided"]`, newest 64) so
a resumed run replaying an approved call still finds its approval.

**What can break:** a run that calls the same tool with different arguments
now pauses once per distinct call instead of once per tool. Callers that pass
no arguments (`HUMAN` workflow nodes, plugin gates) and runs paused by an
earlier release keep matching by tool and category. A custom checkpoint object
used with `enforce_approval` must accept an optional `args_digest` on
`approval_decision` and `await_approval`.

### Workflow `TOOL` nodes are gated under an orchestration context

A workflow run by the orchestrator (`WorkflowFlowHandler`,
`Orchestrator.register_workflow`) now pushes every `TOOL` node call through
`enforce_tool_invocation`, like the Agent and ReAct loops: agent contract,
plugin capability, pre-hooks, autonomy approval, tool-call budget, rate limit
and audit. Before, a `TOOL` node called its function directly, so the same tool
was gated in a chat turn and free in a workflow.

**What can break:** a `TOOL` node that declares no `config["category"]` is
treated as `destructive`, so under the default `SUPERVISED` autonomy level with
no approval channel its run now fails with "requires human approval". Declare
the category on side-effect-free nodes (`.tool(..., category="read_only")`).
A `WorkflowExecutor` called directly, without `gate_context`, is unchanged.

### `A2AClient.invoke` speaks JSON-RPC to `POST {endpoint}/a2a`

The client used to post a legacy message to `{endpoint}/a2a/invoke`, a route
the bundled router never exposed, so every call against an `A2AServer` returned
`404`. It now sends a JSON-RPC 2.0 request to `{endpoint}/a2a` (signing is
unchanged) and maps a JSON-RPC `error` onto a failed `A2AResponse`.

**What can break:** nothing that worked, since the old route did not exist on
this package's server. A third-party peer that implemented `/a2a/invoke`
must serve JSON-RPC at `/a2a` instead.

### `ParallelToolExecutor` runs the full enforcement chokepoint

The executor re-implemented three of the chokepoint's controls (contract,
autonomy approval, tool-call budget) and skipped the rest. It now calls
`enforce_tool_invocation`, so plugin capability checks, the tool rate limit,
veto-capable `pre` hooks and the audit trail apply to parallel calls too. A
denied call is still skipped with a failed `ToolResult`, never raised.

**What can break:** a `pre` hook registered for a tool that used to be ignored
in a parallel run now vetoes it.

### Tool pre-hooks run before the approval gate, and their return value counts

`enforce_tool_invocation` ran the tool pre-hooks last, after the approval,
budget and rate-limit gates. It now runs them right after the contract and
plugin-capability checks: contract → plugin capability → pre-hooks →
redaction → approval → budget → rate limit → audit. A policy decides before a
person is asked, and the reviewer approves the arguments that will run.

A pre-hook's return value used to be ignored. It is now read: `None` allows,
`RequireApproval` and `RedactArgs` (or a list or tuple of them) are
obligations the chokepoint applies, and any other value refuses the call. The
whole contract is in
[Orchestration › Tool hooks](../core-modules/orchestration.md#tool-hooks-hookspy).

**What can break:**

- A pre-hook that returns something other than `None` (a `bool`, a `dict`)
  now blocks every call it matches, with `ToolHookDenied` and the rule
  `hook.invalid_return`. Return `None` to allow.
- A pre-hook now also runs for calls that a later gate refuses. A hook that
  counts or logs "about to run" sees calls that never ran because a reviewer
  denied them or a budget was exhausted. Observe finished calls in a `post`
  hook.
- A hand-written registry placed at `context["tool_hooks"]` must return
  `None` or a `PreHookOutcome` from `dispatch_pre`; another value refuses the
  call. A `dispatch_pre(event)` that does not take `args` keeps working.
- `enforce_tool_invocation` returns the arguments to execute with when a
  pre-hook had personal data masked in them, and `None` otherwise. A caller
  that runs the tool itself passes `accepts_rewrite=True` and executes with
  the returned value. Without it, a hook that asks for a redaction refuses
  the call on that path.
- The argument preview on a pending approval (`args_preview`) is masked with
  the stricter pass of the tool-hook views: a value under a credential-named
  key is blanked, URL userinfo and cookie headers are masked. A reviewer UI
  that showed such a value in clear now shows `[REDACTED]`.

Nothing else moves for existing code: `ToolHookEvent` gained `agent_id`,
`run_id`, `args_view`, `result_view`, `args_view_complete` and
`result_view_complete`, all defaulted; `register()` returns a callable that
removes the registration, where it returned `None`; `post` events dispatched
by the core loops now carry `tenant_id`, `args_digest`, `agent_id` and
`run_id`; `ParallelToolExecutor` accepts `agent_id=` and `run_id=`; the
`tool.invoke` / `tool.blocked` audit records gain `hook_rules`,
`approval_required_by_hook`, `redacted_kinds` and `redaction_matches` when a
hook returned an obligation.

### New seams for tool-loop hosts, MCP tool lists and approval reviewers

Four additions, all additive. Nothing that exists changes behaviour: with none
of them used, every call, event, listing and setting behaves as before.

- **`hook_run_scope`.** A host that owns its tool loop binds an ambient
  `run_id` and `agent_id` around its calls (`baselith.core.orchestration.hooks`,
  also `current_hook_scope` and `HookScope`). The tool-hook events of those
  calls carry them when the call has no id of its own. It reaches hook events
  only, never a ledger key, a checkpoint, an approval request or an audit
  record, and it never turns the idempotency ledger on. Outside a scope,
  `agent_id` and `run_id` resolve as they did. See
  [Orchestration › Naming the calls of a host that owns its tool loop](../core-modules/orchestration.md#hook-run-scope).
- **Tool-list reviewers.** `register_tool_list_reviewer`, `ToolListReview`,
  `MCPServerRef` and `review_tool_list` (`baselith.core.mcp`) let a policy
  withhold a tool from an MCP server's listing before anything registers it
  with a model. `MCPClient` gained a defaulted keyword, `server_name`, and
  `MCPConnectionPool` sets it on the clients it registers when they have none.
  The review is read through the new `MCP_TOOL_REVIEW_TIMEOUT_SECONDS`
  (default `2.0`), and only when a reviewer is registered: the core ships none,
  and with none `MCPClient.list_tools()` returns the server's listing untouched.
  See [MCP › Reviewing a server's tool list](../core-modules/mcp.md#tool-list-review).
- **`list_pending_approvals`.** A read API beside `record_approval_decision`
  (`baselith.core.orchestration.checkpoint_approvals`), returning
  `PendingApproval` entries, newest first, without the person's prompt. The
  `GET /approvals` route is unchanged. See
  [Orchestration › Listing the pending approvals](../core-modules/orchestration.md#listing-the-pending-approvals-list_pending_approvals).
- **A test that pins the gated executors.** `test_chokepoint_coverage.py`
  holds the set of call sites of `enforce_tool_invocation` and a documented list
  of the executors that do not call it. It changes no executor; the list is
  under [What is not gated](../architecture/agentic-patterns.md#what-is-not-gated).

### Unnamed runs label their hook events, and the new seams are tighter

Additive, with one difference you can observe: the tool-hook events of a run
that nothing named now carry ids. Everything else below applies only to code
that uses the seams of the entry above, or to arguments a redaction could not
see before.

**What now differs.** A typed `Agent` run or a `ReActAgent` run with no
checkpoint, no `run_id` passed to `agent.run` and no host `hook_run_scope`
used to send `run_id=None` (and `agent_id=None`, unless the agent had an
`agent_id` attribute or a contract) on the `pre` and `post` events of every
call. They now carry:

- a generated `run_id` (32 hex characters), one per run, the same on both
  phases of every call of that run. Two runs of one agent get two ids, and each
  member run of a `Crew` (or of a group-chat participant that wraps
  `agent.run`) is a run of its own;
- as `agent_id`, the agent's `name` attribute, when the agent object has a
  non-empty string one and neither it nor an ambient scope names the agent
  otherwise. Neither `Agent` nor `ReActAgent` defines `name`, so an agent
  nobody gave one still has `agent_id=None`.

A hook that read `run_id is None` as "this call is outside any run", for
example to skip a check or to share one bucket of state, now sees an id and
takes the other branch. A checkpoint's `run_id`, a `run_id` passed to
`agent.run` and a host's `hook_run_scope` always win, and nothing is generated
for them. A run started from inside another run's tool call, in the same task
context, takes the outer run's ids. Calls made outside those two entry points (a
`ParallelToolExecutor` on its own, a workflow `TOOL` node, a custom caller of
`enforce_tool_invocation`) still carry `None` unless something names them.

The generated ids reach hook events only. They never become an idempotency-ledger
key, a checkpoint id, an audit-record field or an approval request, and no
result object carries them, so ledgers, resumes and approvals behave exactly
as before. See
[Orchestration › Runs nobody named](../core-modules/orchestration.md#generated-run-identity).

**Other changes**, in the order of the entry above:

- **Tool-list reviewers.** With at least one reviewer registered, a tool name
  listed more than once in one listing is withheld, every copy of it, before the
  first reviewer runs (names compare case-sensitively). The identity of an HTTP
  server carries no credential in its path: a segment is kept only when it is a
  plain word or a short version, and every other one is a digest (the rule, and
  what differs for an identity computed before it, are in the entry
  "Unclosed comments, MCP identities and URLs in logs" below). With no reviewer
  registered nothing changes. Rules:
  [MCP › Server identity](../core-modules/mcp.md#server-identity).
- **`RedactArgs` gained `require_match`**, keyword-only, default `False`. With
  `True`, a redaction that masked nothing of its kinds refuses the call instead
  of letting it run unchanged.
- **A redaction no longer misses obfuscated data.** A string argument that
  NFKC normalisation or invisible-character stripping changes, and that holds a
  requested kind only in its normalised form (an IBAN with a zero-width space,
  fullwidth digits), reached the tool unmasked before. It is now replaced whole
  by `[KIND_REDACTED]`, and counts as one in `redaction_matches`. An argument
  that normalisation does not change is masked in place as before. See
  [Orchestration › Obfuscated values](../core-modules/orchestration.md#redaction-obfuscated-values).
- **An IBAN in groups of four is masked whole.** The `iban` pattern matched
  only the compact form, so `DE89 3704 0044 0532 0130 00` lost its middle to the
  card pattern and came out as `DE89 [CREDIT_CARD_REDACTED] 00`. It now matches
  both forms, is listed before `credit_card`, and a hook redaction applies its
  kinds in the order of the PII table. Text the card pattern used to mask first
  and a pattern listed after it no longer sees is now reported under `iban`.
  See [Orchestration › The order kinds are applied in](../core-modules/orchestration.md#redaction-kind-order).
- **`record_approval_decision`** gained four defaulted keywords,
  `expected_tool`, `expected_digest`, `allow_overwrite` and `reason_out`, and
  `baselith.core.orchestration.checkpoint_approvals` the three reason constants
  `DECISION_NO_PENDING`, `DECISION_MISMATCH` and `DECISION_ALREADY_DECIDED`.
  Left at their defaults the call records into any pending request, replaces an
  existing decision and raises on a store conflict at once, as it did. See
  [Orchestration › Binding a decision to the request the reviewer saw](../core-modules/orchestration.md#binding-a-decision).

### Unclosed comments, MCP identities and URLs in logs

Three behaviours change and none has a setting. Two alter what a function
returns, the third what is written to a log.

**What now differs.**

- **`IndirectInjectionScanner.sanitize()` after an unclosed `<!--`.** The
  comment now runs to the end of the text, as a browser reads it, so
  `sanitize()` removes everything from a stray `<!--` on. It used to leave the
  text after the marker in place. `scan()` takes that tail as the body of a
  comment and reports `html_comment` when it reads as an instruction; it
  reported nothing. A text whose comments are all closed gives the result it
  gave. `scan_external_content` sanitizes only content the scan flagged, so a
  page with a stray `<!--` and nothing else suspicious still comes back whole,
  and a flagged page cut off inside a comment comes back shortened at it. Code
  that stores the sanitized text of truncated pages now stores less of it.
- **The comment, markdown-link and secret-assignment scans are linear.** The
  scanner's HTML-comment and exfiltrating-link scans and the code reviewer's
  secret-assignment pattern no longer backtrack. They find the same matches,
  apart from the unclosed comment above; a 64 KB hostile text that took them
  seconds (more than 20 s for the link scan) takes milliseconds. See
  [Guardrails › Linear-time scans](../core-modules/guardrails.md#linear-time-scans).
- **The log field `url=` is `server=`.** The `mcp_client_connected` record of an
  HTTP client carried `url=<the URL as given>` and now carries
  `server=<identity>`; the URL is never logged. A log query, dashboard or alert
  that reads `url` on that event has to read `server`. The `command` of the
  `mcp_client_connecting` record has the URLs inside its arguments masked, and
  the "OAuth endpoint must use https" error quotes the endpoint's identity
  instead of the URL cut at 120 characters.
- **`httpx` and `httpcore` log records are masked.** `configure_logging()`
  mounts a filter on those loggers, so a line such as
  `HTTP Request: POST https://host/s/<token>/mcp?token=<value>` is written with
  the URL masked: userinfo removed, each path segment that is not a plain word
  or a short number a `<h:...>` digest, credential-like query values
  `[REDACTED]`, the fragment dropped. Scheme, host and port are kept. A search
  of the logs for a request URL by a path segment or a query value no longer
  finds it. See
  [Observability › URL masking](../core-modules/observability-module.md#url-masking).

Rules and examples:
[MCP › Server identity](../core-modules/mcp.md#server-identity).

### Plugin core bounds name the public core release

`min_core_version` / `max_core_version` are compared with `CORE_VERSION`
(`baselith/core/_core_version.py`) by the plugin loader, `baselith plugin add`, the plugin
update checker and the upgrade checklist — no longer with `baselith.core._version`. In the
core project the two numbers are equal, so nothing changes there. A downstream
distribution that versions its own `baselith/core/_version.py` independently must restate
its plugins' bounds as public core releases: a floor written in the
distribution's own numbering (`1.0.0` against a public `0.42.1`) now refuses the
plugin. The upgrade checklist's plugin check, previously reported as not
computed in a distribution, now runs there. `plugin_compatibility()` lost its
`framework_version`, `core_version` and `distribution` parameters.

### `POST /chat/stream` is real Server-Sent Events

It answers `text/event-stream` with one `data:` frame per model chunk, an
`event: error` frame on a mid-stream failure, and a terminal `event: done`
carrying `data: [DONE]`. It previously answered `text/plain` with the tokens
concatenated.

**What can break:** a client that read raw chunks now sees a `data:` prefix on every line.
Read *lines*, strip the field prefix and stop at `event: done`. Both first-party
SDKs and the operator console decode the framing for you; the Python and
TypeScript SDKs raise/throw `ChatStreamError` on `event: error` rather than
yielding it as text.

The stream is now also bounded by `CHAT_STREAM_TIMEOUT_SECONDS` (default
`300.0`) and stops as soon as the client disconnects, which releases the upstream
LLM call instead of leaving it running.

See [REST API › `POST /chat/stream`](../api/rest.md#post-chatstream-sse-streaming).

### SSE streams carry ids, heartbeats and a JSON error payload

`POST /chat/stream` and `GET /runs/{run_id}/events` now prefix every event
with an `id:` line and send a `: keepalive` comment every
`SSE_HEARTBEAT_SECONDS` (default `15`) of silence; the run feed also stops as
soon as the client disconnects. The chat stream's `event: error` data is now
JSON — `{"code": "stream_failed", "detail": "stream failed", "request_id": "…"}`
— instead of the bare text `stream failed`.

**What can break:** a hand-written SSE parser that treats every line as data,
or matches `data: stream failed` literally. Ignore lines starting with `:` and
unknown fields (`id:`), and read the error payload as JSON. Both SDKs (which
now expose the error's `code` and `request_id`) and the operator console
already do.

### Every API router is versioned; the unprefixed paths are deprecated

`/compliance`, `/approvals`, `/runs`, `/webhooks`, `/privacy`, `/prompts`,
`/agent` and `/api/plugins` are now also served under `/v1`, like `/chat`,
`/index`, `/reindex` and `/feedback` already were. The unprefixed copies keep
working but are `deprecated` in OpenAPI and answer with
`Deprecation: @1791072000` and `Link: </v1/…>; rel="successor-version"`.
`POST /agent/async` returns a `/v1` `status_url` and a `Location` header.
Probes, `/metrics`, `/status` and `/admin/*` are unchanged.
**Action:** move clients to `/v1/...` (the SDKs already use it). See
[REST API › API Versioning](../api/rest.md#api-versioning).

### The WebSocket chat channel is served at `/v1/chat/ws`

`/v1/chat/ws` is now the canonical path; `/chat/ws` keeps working but is
deprecated. A WebSocket handshake carries no `Deprecation` header a client
reliably sees, so the deprecation is announced in the docs only.
**Action:** point WebSocket clients at `/v1/chat/ws`. A reverse proxy that
matched `/chat/ws` exactly for its Upgrade handling must match the `/v1` path
too (the shipped nginx config routes both through `location /`).

### API responses are typed in OpenAPI

Chat, feedback, async runs, indexing, prompts, privacy, tenants, approvals,
runs and webhooks now declare response models, and their error statuses are
documented as `ProblemDetails` (`application/problem+json`). The JSON bodies
on the wire are unchanged. **Action:** none for HTTP clients; a client
generated from the OpenAPI document gets typed response classes instead of
untyped maps once regenerated.

### `POST /reindex` and `POST /admin/reindex` answer `202`

Reindexing now runs in the background: the response is `202` with
`{"status": "scheduled", "mode": "incremental", "status_url": "/v1/index/status"}`
and a `Location` header, instead of `200` with `new_files_indexed` after the
whole pass. **Action:** poll `status_url` until `running` is `false`; the count
is `last_new_documents`. `POST /index/bootstrap` likewise answers `202` with a
`status_url`.

### List endpoints are cursor-paginated

The compliance, webhooks, prompts, approvals and run-history list endpoints
accept `limit` (`1..200`, default `50`) and `cursor`, and answer `next_cursor`
and `has_more` beside the existing list key; `count` is the size of the page.
**What can break:** a client that expected the whole collection in one body —
it now gets the first 50 items; follow `next_cursor`. A `limit` above 200 on
`GET /webhooks/deliveries` is now a `422` instead of being clamped. See
[REST API › Pagination](../api/rest.md#pagination).

### Middleware refusals are problem documents; payloads are bounded

The `429` budget breach, the plugin-activation `503`, the CSRF `403` and the
idempotency `400`/`409`/`422` are now `application/problem+json` with a
stable `code` and `request_id`, instead of `{"detail": ...}` /
`{"error", "message"}`; a budget breach no longer echoes the configured
thresholds. Identifiers (`conversation_id`, `kb_label`, `tenant_id`, tenant
`id`) are capped at 128 characters, and webhook, compliance and prompt payloads
carry explicit length / item-count bounds — oversized input is a `422`.

### A2A: `/.well-known/agent-card.json` is the canonical discovery path

`/.well-known/agent.json` remains a served alias with an identical body, so
nothing breaks — but point new peers at the 0.3.0 path. The card also gained
`preferredTransport`, `securitySchemes` and `security`, and **no longer emits**
the non-spec `protocols` member (the field and its `from_dict` reading stay for
backward compatibility).

The push-notification methods were renamed to
`tasks/pushNotificationConfig/{set,get,list,delete}`; the 0.2 spellings
`tasks/pushNotification/{set,get}` are answered identically and logged as
deprecated. `TaskState` gained `auth-required` and `unknown`, both non-terminal —
deserializing a peer's task in either state no longer raises.

See [A2A Protocol](../core-modules/a2a.md).

### MCP `SessionStore` methods are async

`create`, `touch` and `terminate` are coroutines on both `SessionStore` and the
new `RedisSessionStore`; they must be awaited. The class keeps its name and its
`baselith.core.mcp.http_transport` import path. Sessions are now Redis-backed
automatically when the deployment declares `CACHE_BACKEND=redis`, which makes
them shared across replicas.

MCP capability advertisement is now gated on the negotiated protocol era: the
legacy `initialize` handshake no longer promises `listChanged` or the tasks
extension, and the modern `server/discover` no longer advertises `logging`.

See [MCP › Session storage](../core-modules/mcp.md#session-storage).

### `estimate_cost` renamed its first two parameters

`baselith.core.models.pricing.estimate_cost(model_id, input_tokens, output_tokens, ...)` —
they were `prompt_tokens` / `completion_tokens`. **Positional callers are
unaffected; keyword callers are not.** `ModelPrice.estimate` keeps the older
names.

The function also gained `cache_read_tokens`, `cache_write_tokens` and `batch`,
matching the `Usage` fields the LLM service layer produces.

See [Domain Models › Pricing](../core-modules/models.md#pricing).

### The typed `Agent` can raise two new exceptions

`Agent.run()` may now raise `BudgetExceededError` (an ambient `LoopBudget` cap
was hit — fail-closed) and `ApprovalPendingError` (a tool needs a human decision
and the run pauses durably; only reachable when the agent was given an
`autonomy_policy`). Callers that previously handled only
`AgentOutputValidationError` and `RuntimeError` should widen.

See [Agent API › What `run()` raises](../core-modules/agent.md#what-run-raises).

### Secrets: `env` and `file` cannot be re-registered

`SECRETS_BACKEND` now also resolves providers published in the
`baselith.secrets_providers` entry-point group, so installing a provider package
is enough. In return, `register_secrets_provider("env", ...)` and
`register_secrets_provider("file", ...)` raise `ValueError`, and a registered
factory that returns something other than a `SecretsProvider` raises
`TypeError` on first use. Resolution never falls back to `env`.

See [Security](../core-modules/security.md).

### A broken agent stream raises `StreamInterruptedError`

`Agent.run_events` streams text token by token where the provider supports it
(`LLM_STREAM_AGENT_TEXT=false` restores one chunk per model turn). A stream
that breaks **after** text has reached the caller raises
`StreamInterruptedError` (`baselith.core.services.llm.exceptions`) instead of
failing over and replaying the turn, which would have sent the same text twice.
Catch it where you consume the event stream.

### Fewer exceptions are swallowed

Every silent `except Exception: pass` in the framework is gone. Most now log;
some catch only the errors the code can actually meet, so an unexpected error
that 0.x hid now propagates. `DistributedLock.release()` re-raises a
`CancelledError` it used to swallow, after deleting the lock key.

### The `baselithbot` plugin is no longer bundled

It was removed from the `baselith-core` distribution. A deployment that enabled
it in its plugin configuration must remove the entry.

### The compliance governance artefacts were removed from baselith-core in 1.7

Announced in 1.6, removed in 1.7. These pieces of `baselith.core.compliance`
**are gone from `baselith-core`, and no replacement is shipped in this package**:

- Annex IV technical documentation, the Art. 9 risk file, Art. 13 instructions
  for use and the Art. 27 FRIA;
- the GDPR Art. 30 ROPA and Art. 35/36 DPIA;
- Art. 72 post-market monitoring and the review sweep over these records, with
  the services built for them;
- the seven durable stores of those records in
  `baselith.core.compliance.persistence`: `SQLiteTechnicalDocumentationStore`,
  `SQLiteFriaStore`, `SQLiteRopaStore`, `SQLitePostMarketStore`,
  `SQLiteRiskManagementStore`, `SQLiteInstructionsStore` and `SQLiteDpiaStore`;
- the SOC 2 engine, the whole `baselith.core.compliance.soc2` package: scopes,
  controls, evidence, readiness, the criteria catalogue, the starter controls,
  the auditor's package and its stores.

**What changes for your code:**

- The package no longer exports 44 names: `AnnexIVSection`, `ComplianceReviewScheduler`, `DataProtectionImpactAssessment`, `DpiaRisk`, `DpiaService`, `DpiaTrigger`, `FriaRisk`, `FriaService`, `FundamentalRightsImpactAssessment`, `HarmCategory`, `IdentifiedRisk`, `InMemoryPostMarketStore`, `InstructionsForUse`, `InstructionsService`, `InternationalTransfer`, `LawfulBasis`, `MonitoringMetric`, `PostMarketMonitoringPlan`, `PostMarketObservation`, `PostMarketService`, `PostMarketStore`, `ProcessingActivity`, `ProcessingRole`, `RiskLikelihood`, `RiskManagementService`, `RiskManagementSystem`, `RiskSeverity`, `RiskTreatment`, `RopaService`, `TechnicalDocumentation`, `TechnicalDocumentationService`, `draft_from_system`, `draft_instructions`, `get_dpia_service`, `get_fria_service`, `get_instructions_service`, `get_post_market_service`, `get_risk_management_service`, `get_ropa_service`, `get_technical_documentation_service`, `reset_artefact_services`, `reset_document_services`, `reset_post_market_service`, `sweep_summary`.
  Reading one raises `AttributeError: <name> was removed from
  baselith.core.compliance in 1.7; no replacement is shipped in this package`
  (`from baselith.core.compliance import <name>` reports it as an `ImportError`,
  as Python does for any name a package does not define).
- The defining modules are gone: `annex_iv`, `risk_management`, `instructions`,
  `fria`, `ropa`, `dpia`, `post_market`, `post_market_service`, `review_sweep`,
  `documents` and `artefact_services`. Importing one is a plain
  `ModuleNotFoundError`, and so is importing `baselith.core.compliance.soc2` or
  anything below it.
- `baselith.core.compliance.persistence` exports `RecordExistsError`,
  `SQLiteAiSystemStore` and `SQLiteJsonStore` only.
- `baselith.core.api.startup_checks` no longer exports `start_post_market_sweep`
  and `stop_post_market_sweep`, and the application no longer starts a review
  sweep: setting `COMPLIANCE_POST_MARKET_SWEEP_ENABLED` starts nothing.

**What changes on the wire:** seventeen operations under `/compliance` (and the
same under `/v1/compliance`) answer `404`. In the OpenAPI document and the
`sdk/openapi.json` snapshot they are gone.

| Route group | Removed under `/compliance` and `/v1/compliance` |
|---|---|
| Technical documentation | `/documentation`, `/documentation/draft` |
| FRIA | `/fria` |
| ROPA | `/ropa` |
| Post-market monitoring | `/post-market`, `/post-market/{plan_id}/observe`, `/post-market/{plan_id}/review` |
| Risk management | `/risk-management`, `/risk-management/{file_id}`, `/risk-management/{file_id}/review` |
| Instructions for use | `/instructions`, `/instructions/{instructions_id}`, `/instructions/draft`, `/instructions/{instructions_id}/issue` |
| DPIA | `/dpia`, `/dpia/{assessment_id}/complete`, `/dpia/{assessment_id}/prior-consultation` |

The two `/automated-decisions` routes under the same prefix stay: they serve
`baselith.core.privacy.automated_decisions`.

**What changes in the environment:** twelve `COMPLIANCE_*` variables no longer bind
anything. A deployment that still sets them boots as before; the values are
ignored.

```text
COMPLIANCE_FRIA_DB_PATH               (default: unset)
COMPLIANCE_ROPA_DB_PATH               (default: unset)
COMPLIANCE_SOC2_DB_PATH               (default: unset)
COMPLIANCE_PROVIDER_NAME              (default: unset)
COMPLIANCE_PROVIDER_CONTACT           (default: unset)
COMPLIANCE_DPO_CONTACT                (default: unset)
COMPLIANCE_DOCUMENTS_DB_PATH          (default: unset)
COMPLIANCE_RISK_DB_PATH               (default: unset)
COMPLIANCE_INSTRUCTIONS_DB_PATH       (default: unset)
COMPLIANCE_POST_MARKET_DB_PATH        (default: unset)
COMPLIANCE_DPIA_DB_PATH               (default: unset)
COMPLIANCE_POST_MARKET_SWEEP_ENABLED  (default: false)
```

`COMPLIANCE_ENABLED`, `COMPLIANCE_BLOCK_PROHIBITED_PRACTICES` and
`COMPLIANCE_REGISTRY_DB_PATH` keep their meaning.

**What changes in the posture check:** the compliance profiles
(`BASELITH_COMPLIANCE_PROFILE`) ask for the settings of what this package
provides and no longer for the stores or the review sweep of the removed
artefacts. The `gdpr`, `ai-act-high-risk` and `full` profiles drop the five store
paths and `COMPLIANCE_POST_MARKET_SWEEP_ENABLED`; the inventory's
`COMPLIANCE_REGISTRY_DB_PATH` stays required by `ai-act-high-risk` and `full`. A
deployment in strict mode (`BASELITH_COMPLIANCE_PROFILE_STRICT=true`) no longer
has to set variables nothing reads to start, and its report no longer calls the
posture satisfied on the strength of a store this package does not hold. The
obligations of the removed artefacts are not evaluated by a profile. Whatever
provides them can add its own requirements to the same report through
`baselith.core.compliance.register_profile_requirements`; see
[AI Governance & Compliance](../core-modules/compliance.md#adding-requirements-to-a-posture).

**What stays:** the AI-system inventory (the types, Art. 5 screening, Art. 6
classification, the registry and its SQLite store), the deployment-posture check
(`baselith.core.compliance.profile`), the evidence-collector seam in
`baselith.core.compliance.evidence` (`EvidenceDraft`, `EvidenceOutcome`,
`CollectorSpec`, `register_evidence_collector`, `registered_collectors`) and, in
`baselith.core.compliance.persistence`, `RecordExistsError`, `SQLiteJsonStore` and
`SQLiteAiSystemStore`. The collector seam registers no collector of its own: core
ships none. The posture-requirement seam
(`baselith.core.compliance.profile_sources`: `register_profile_requirements`,
`unregister_profile_requirements`, `registered_profile_sources`, and `Requirement`
exported next to them) is new in 1.7 and registers no source of its own either.

**Action:** if your code imports any of the names, modules or stores above,
stop depending on them before you upgrade, and take any client of the removed
routes off them. See [AI Governance & Compliance](../core-modules/compliance.md).

---

## Operations

### Durable runs resume automatically, under a per-run lease

Four changes to checkpointed runs an operator will notice
([Orchestration › Durable checkpointing](../core-modules/orchestration.md#durable-checkpointing-resume)):

- **Auto resume is on for a durable store.**
  `ORCHESTRATOR_CHECKPOINT_RESUME_ON_STARTUP` is now unset by default, which
  starts the recovery loop when the checkpoint backend resolves to `postgres`
  or `sqlite` (it stays off for `memory`). Runs a crash or restart left
  `running` are re-entered — their completed tool steps replay, the rest of the
  loop runs again, including LLM calls. Set it to `false` to keep the previous
  behaviour (only the fail-only stale sweep).
- **A lease, not silence, decides ownership.** Each executing attempt holds
  `owner` + `lease_expires_at` on its checkpoint, renews it on every tool step
  and from a heartbeat (`ORCHESTRATOR_CHECKPOINT_LEASE_SECONDS`, default 60),
  and the sweep resumes a run only once its lease has expired — after a crash,
  about one lease length plus one sweep interval later. A long LLM or tool call
  is no longer mistaken for a dead worker. `ORCHESTRATOR_RECOVERY_RESUME_AFTER_SECONDS`
  now only applies to runs without a lease (in flight across the upgrade).
  On Postgres lease expiry is computed and checked with the database clock
  (`now()` in the SQL), so replica clock skew does not affect ownership;
  SQLite and in-memory stores are single-host and use the process clock.
- **Migration 013** adds the nullable `owner` and `lease_expires_at` columns to
  `agent_checkpoints` (catalog-only, no rewrite). Run it before the new code
  serves traffic; with `DB_SCHEMA_CHECK` at its production default a stale
  schema refuses to start anyway. SQLite checkpoint files are upgraded in place
  on open.
- **Writes are compare-and-swap.** A checkpoint write from a stale copy now
  raises `CheckpointConflictError` instead of overwriting newer state, and the
  run stops with `{"error": true, "checkpoint_conflict": true}`. Calling
  `process(run_id=X)` **without** `resume=True` for an `X` that already exists
  raises it too (it used to overwrite the old run). Code that saved a brand-new
  `Checkpoint(run_id=X)` over an existing run must load it first.
  `POST /approvals/{run_id}/resume` answers **409** while another executor
  holds the run.

Also new: the budget snapshot is saved with every tool step (a crash no longer
resets the caps), the request inputs (strategy, tool names, history,
attachment references; never secrets) are restored on every resume — install
`set_resume_tool_resolver` so a resumed ReAct run can rebuild its tools — and
the boot log warns `checkpoint_backend_not_durable` when
`ORCHESTRATOR_CHECKPOINT_BACKEND=auto` falls back to the in-memory store.

### Retries and redeploys resume runs instead of restarting them

Durability now reaches the entry points and runners that had none
([Orchestration › Composite runners](../core-modules/orchestration.md#composite-runners-child-scopes-and-what-each-one-records)):

- **A shutdown no longer fails in-flight runs.** A run cancelled while the
  process is draining (SIGTERM, a rolling deploy) is saved `running` with a
  `yielded_for_shutdown` marker and its lease released; the next recovery
  sweep on any replica resumes it at once. Only a cancellation outside a drain
  (client disconnect, explicit cancel, timeout) still fails it with
  `cancelled`. Its run-event stream now ends with `interrupted_by_shutdown`.
- **`POST /chat` names its run.** For an authenticated, non-anonymous caller
  the run id is derived from the request's `Idempotency-Key`, scoped to tenant
  and user. A client retrying with the same key resumes the run, or gets the
  recorded answer of one that already completed, instead of starting over; a
  retry while the first attempt still executes answers **409**. A key reused
  for a different query starts a fresh run. Without the header, or from an
  anonymous caller, every request is a fresh run: `X-Request-ID` is never a
  replay key, since the client picks it and responses and logs echo it.
- **An RQ agent-run retry resumes its run.** Every attempt of a job runs under
  `agent_job_run_id(job_id)`, so completed steps replay and the tool ledger
  matches. When the recovery sweep finishes a run whose worker died, the
  TaskTracker and the `agent.completed` / `agent.failed` webhook are updated
  as if the job had finished it — at least once: a later retry of the same job
  reports again. `ChatService.handle_chat_async` takes keyword-only `run_id`
  and `extra_context`; a test double that replaces it must accept them.
- **Crews, group chats, swarms and Tree-of-Thoughts searches record their
  units** under the run's checkpoint — explicit (`Crew.run(checkpoint=...)`,
  `GroupChat.run(..., checkpoint=...)`, `solve(checkpoint=...)`) or the
  ambient one the orchestrator binds while a handler runs. A resumed run skips
  finished tasks, rounds, sub-tasks and LLM calls. Results of those units are
  now persisted, so they must be JSON-serialisable (structured `output_type`
  models are dumped and re-validated). Under a checkpoint, a crew task's agent
  keys its idempotency-ledger entries by `<run_id>/<scope path>`, not the bare
  run id.
- **Workflow AGENT nodes receive `checkpoint=`** when their agent's `run`
  accepts it, so an interrupted crew or agent node resumes inside the node
  rather than re-running it whole.
- **Plugin agents.** Inside a checkpointed run, the coding agent records each
  model answer and sandbox test run, so a resumed run continues from the first
  unfinished step. A browser task is recorded as one step: a finished task
  replays its result without screenshots; an interrupted task that already
  clicked or typed returns a failed "interrupted" result instead of re-running,
  while a read-only one re-runs from scratch. The reasoning-agent flow handler
  records the whole Tree-of-Thoughts search.
- **A2A and MCP tasks no longer poll forever.** A2A tasks left
  `submitted`/`working` by a crash are failed when `tasks/get` or
  `tasks/resubscribe` finds them silent for longer than
  `A2AServer(orphan_timeout_seconds=3600.0)` (`None` restores the old
  behaviour), and `baselith.core.a2a.task_orphans.sweep_orphaned_tasks` does
  the same across a whole in-memory or Postgres store. MCP tasks end `failed`
  when their driver ends without a result or after
  `TaskStore(max_working_seconds=3600.0)` of work. Raise either timeout above
  your longest legitimate background job. MCP task handles now survive a
  restart with a Postgres task store (below).

### Model turns, streams, subgraphs and colony auctions are recorded too

The units the previous change left re-running on resume are now steps of the
run's checkpoint
([Orchestration › Composite runners](../core-modules/orchestration.md#composite-runners-child-scopes-and-what-each-one-records)):

- **Every model turn of a checkpointed `Agent.run`** (an `llm_turn` step:
  the full response, tool-call requests and thinking blocks included). A
  resumed agent no longer calls the model for the turns it already had: it
  continues from the first unrecorded turn, so a crash after nine turns of a
  ten-turn run costs one model call, not ten. A replayed turn charges no cost
  or tokens to the budget but still counts as an iteration. Under a
  checkpoint a run's step count grows by one per turn, and each turn's
  response is persisted (JSON) in the checkpoint row. A resumed run whose
  agent changed its model, system prompt, tools or output schema runs afresh.
- **Streams are checkpointed runs.** With a checkpoint store,
  `process_stream` creates (or with `resume=True` claims) a checkpoint, binds
  it for the handler and records the delivered answer when the stream
  completes; a disconnected stream is recorded `failed`/`cancelled` (a drained
  one `running`, yielded). `POST /chat/stream` names the run from an
  authenticated caller's `Idempotency-Key` like `POST /chat`: a retry replays
  a completed answer — honouring `Last-Event-ID`, which used to be ignored —
  or resumes an interrupted run behind a new `event: reset` frame, and answers
  **409** while the first attempt still streams. A client that sends
  `Last-Event-ID` must handle `event: reset` (discard its partial text). A
  streamed run now costs the same checkpoint writes as a non-streamed one (one
  at the start, overlapped with memory recall, one at completion), and the
  recovery sweep finishes a crashed stream through `process()`.
  `ChatService.handle_chat_stream_async` takes a keyword-only `run_id`, and
  `Orchestrator.process_stream` takes `run_id` and `resume`.
- **SUBGRAPH nodes resume inside.** The nested workflow runs under the node
  visit's scope, so its finished inner nodes replay; the nested definition is
  pinned under `workflow_version@<scope path>` in the run's `plugin_data`.
- **Colony auctions are recorded.** Under an ambient checkpoint (a
  `ColonyNodeAdapter` workflow node), `Colony.execute_batch` records each
  task's bids, winner and result: a resumed batch reinstates the recorded
  winner instead of re-auctioning and never re-executes a finished task. The
  batch body moved to `baselith/core/swarm/colony_batch.py`; results must be
  JSON-serialisable under a checkpoint.

A browser task interrupted after it clicked or typed still returns a failed
"interrupted" result instead of resuming — the live page cannot be rebuilt
([Agents › BrowserAgent](../core-modules/agents.md#durability-in-a-checkpointed-run)).

### MCP task handles survive a restart

`MCP_TASK_STORE_BACKEND` (default `auto` = `postgres` when `POSTGRES_ENABLED`,
else `memory`) writes every `io.modelcontextprotocol/tasks` status transition
to the new `mcp_tasks` table (migration `015_mcp_tasks`; run migrations before
deploying). After a restart, or on another replica, `tasks/get` returns the
stored status and result instead of `Unknown task`. A task that was still
`working`/`input_required` when its process died is failed with
`Task orphaned: its worker ended without a result.` once its 60 s lease
lapses; the work itself is not re-run. `tasks/update` and `tasks/cancel` on a
task still running on another instance now answer `-32602` ("running on
another server instance"), so route a session's follow-ups to the instance
that created its tasks. Set `MCP_TASK_STORE_BACKEND=memory` to keep the
previous process-local behaviour.

### Production refuses to start on a stale schema (`DB_SCHEMA_CHECK`)

With `APP_ENV=production` and `DB_SCHEMA_CHECK` unset, startup now **aborts**
when the database's Alembic revision is behind the packaged head (it used to
log an error and serve). The Helm pre-upgrade migration Job and the Docker
entrypoint migrate first, so they are unaffected. A deployment that rolls out
first and migrates out of band afterwards must set `DB_SCHEMA_CHECK=warn`
**before** upgrading. A database *ahead* of the head (a rollback) only warns.
See [DB › Schema revision check](../core-modules/db.md#schema-revision-check-at-startup-db_schema_check).

### Longer Helm grace period; readiness fails while draining

`terminationGracePeriodSeconds` goes from 45 to **80** (preStop 5 s + HTTP drain
30 s + a 40 s teardown budget + 5 s margin), so a rollout that waits on old pods
takes up to 35 s longer per pod. An override below 80 cuts the teardown short:
usage sinks, the audit flush, telemetry and the connection pools no longer get
their reserved time. `/health/ready` answers `503 {"status": "draining"}` as soon
as shutdown starts. See [Runtime tuning](runtime-tuning.md).

### `queue worker --concurrency` above 1 runs a supervisor

`baselith queue worker --concurrency N` (N > 1) now runs a supervisor process that
forwards `SIGTERM` to its N children, restarts a child that crashes (with
backoff) and kills stragglers after the stop timeout. Children run in their own
process group, so a terminal `Ctrl-C` reaches them once, through the supervisor.

### PostgreSQL connections carry connect and keepalive deadlines

Every connection string now gets `connect_timeout`, TCP keepalives and
`tcp_user_timeout` (`DB_CONNECT_TIMEOUT`, `DB_TCP_*`), unless the DSN already
sets them. A failover is noticed in about a minute instead of the OS default of
up to fifteen. Set a value to `0` to hand it back to libpq and the OS.

### `EvaluationService` samples instead of judging every flow

With `EVAL_ENABLED=true`, the `EvaluationService` used to send **every**
successful flow to the LLM judge. It now evaluates a deterministic sample
(`EVAL_ONLINE_SAMPLE_RATE`, default `0.05`) with cheap deterministic checks,
and the judge is opt-in on top: `EVAL_ONLINE_JUDGE_RATE` defaults to `0.0`, so
no `EVALUATION_COMPLETED` is emitted until it is raised. A deployment whose
`OptimizationLoop` or learning subsystems relied on judging every flow sets
`EVAL_ONLINE_SAMPLE_RATE=1.0` and `EVAL_ONLINE_JUDGE_RATE=1.0` to keep the old
behaviour. The service is also started at boot only when `EVAL_ONLINE_ENABLED`
is on as well (or a plugin requires the `evaluation` resource, as before).

`FLOW_COMPLETED` is now emitted **after** the output guard: its `response` is
the guarded text the user received (PII redacted), not the handler's raw
answer, and streamed answers emit it too (`streamed: true`). See
[Evaluation › Online evaluation](../core-modules/evaluation.md#online-evaluation).

### The online quality monitor is fleet-wide under Redis

With `CACHE_BACKEND=redis`, online evaluation's quality monitor now aggregates
every worker's sampled traffic through Redis, and one elected worker announces
each transition: `EVALUATION_DEGRADED` / `EVALUATION_RECOVERED` arrive **once
per fleet** instead of once per worker that crossed the line, on the event bus
of the elected worker only. Their payload gains `state` and `scope`
(`fleet` / `worker`), and both are also delivered as the `evaluation.degraded` /
`evaluation.recovered` webhooks to the endpoints of `EVAL_ONLINE_WEBHOOK_TENANT`
(default `default`) when `WEBHOOKS_ENABLED` is on. `GET
/v1/evaluation/online/summary` reports the fleet's windows and says so in a new
`scope` field. Set `EVAL_ONLINE_FLEET=false` to keep the per-worker monitor;
without Redis as the cache backend nothing changes. See
[Evaluation › Fleet-wide monitoring](../core-modules/evaluation.md#fleet-monitoring).

### Metrics and spans follow the OpenTelemetry GenAI conventions

- The Prometheus label `gen_ai_system` on the `gen_ai_client_*` metrics is
  renamed **in place** to `gen_ai_provider_name`. Dashboards and alerts that
  filter or group on the old label return nothing until rewritten; a
  `label_replace` bridge is in
  [Observability › GenAI semantic conventions](../core-modules/observability-module.md#genai-semantic-conventions-genai_semconvpy).
- Spans carry `gen_ai.provider.name` (`gen_ai.system` is still emitted for one
  deprecation window), and report `aws.bedrock` / `gcp.vertex_ai` when Claude is
  served through those backends.
- Span `gen_ai.usage.input_tokens` now **includes** cached tokens, as the spec
  requires; cost accounting is unchanged.
- `gen_ai.response.finish_reason` (string) is replaced by
  `gen_ai.response.finish_reasons` (array).

---

## Configuration

### String-collection settings accept CSV, and split on a literal comma

The settings that hold a collection **of strings** — `ALLOW_ORIGINS`,
`TRUSTED_HOSTS`, `API_KEYS_*`, `OIDC_ROLE_MAP`,
`METRICS_TENANT_LABEL_ALLOWLIST` and the rest — now carry
`Annotated[..., NoDecode]` plus a `mode="before"` validator, so a plain
comma-separated value works and a **blank** value is an empty collection rather
than a `SettingsError` out of the whole settings class. Previously both raised,
which meant copying `.env.example` verbatim could break a subsystem by leaving a
key empty.

The parser (`baselith.core.config._collections.csv_list`) splits on a **literal comma**. A
value that legitimately contains one — a credential, an algorithm token, a
description — cannot be expressed in the CSV form. Both forms are accepted, so
use the JSON one there:

```bash
# Wrong: split into two useless entries
SOME_KEYS=abc,def-with,comma

# Right
SOME_KEYS=["abc", "def-with,comma"]
```

!!! warning "Nested-object settings are still JSON-only"
    Three settings hold a mapping of *objects*, not strings, and have no
    `csv_list` validator — pydantic-settings JSON-decodes them exactly as before,
    and a non-JSON value still raises `SettingsError` out of the whole class:

    | Setting | Shape |
    |---|---|
    | `MCP_SERVERS` | `dict[str, MCPServerSpec]` (`baselith/core/config/mcp.py`) |
    | `PLUGIN_PLUGIN_CONFIGS` | `dict[str, dict[str, Any]]` (`baselith/core/config/plugins.py`) |
    | `WORLD_MODEL_RISK_WEIGHTS` | `dict[str, float]` (`baselith/core/config/world_model.py`) |

    `MCP_SERVERS=weather` fails; `MCP_SERVERS='{"weather": {...}}'` is the only
    accepted form. There is no CSV spelling for a nested object, so this is a
    documented limit rather than a gap to close.

See [Configuration › Collection settings](../core-modules/config.md#collection-settings).

### Exact Claude token counting is opt-in

`BASELITH_EXACT_TOKEN_COUNTING` (default off) enables
`anthropic.messages.count_tokens` for `claude*` models. An `ANTHROPIC_API_KEY`
alone does **not** enable it: a key is present in most production deployments
already, and this call is a blocking network request.

It only ever runs from `estimate_tokens_async`, off the event loop via
`asyncio.to_thread`. The synchronous `estimate_tokens()` never makes the call
regardless of the setting — several call sites invoke it once per streamed delta.
`count_tokens_exact_available()` reports whether the setting, the SDK and the key
are all present.
The key is resolved through `LLMConfig.anthropic_api_key`, so
`LLM_ANTHROPIC_API_KEY` works as well as the bare `ANTHROPIC_API_KEY`, and a
blank value counts as unset.

### Other new switches worth knowing

| Variable | Default | Effect |
|---|---|---|
| `BASELITH_DISABLE_PLUGIN_ENTRY_POINTS` | `false` | Ignore installed distributions advertising the `baselith.plugins` entry-point group, considering only the `plugins/` directory. |
| `BASELITH_PLUGIN_TASK_CANCEL_TIMEOUT` | `10` | Seconds teardown waits for a plugin's cancelled background tasks. `0` means cancel and do not wait. |
| `MCP_TOOL_CALL_TIMEOUT_SECONDS` | `60.0` | Server-side deadline on one `tools/call`. `0` disables. |
| `MCP_MAX_TOOL_RESULT_BYTES` | `1048576` | Cap on a serialized tool result; over it, text collapses into a truncated block and `structuredContent` is dropped. `0` disables. |
| `MCP_TOOL_REVIEW_TIMEOUT_SECONDS` | `2.0` | Budget of each MCP tool-list reviewer per listing, in seconds (greater than `0`). Read only when a reviewer is registered; the core registers none. |
| `AUDIT_CHAIN_HMAC_KEY` | unset | Keys the audit chain digest (HMAC-SHA256 instead of plain SHA-256). |
| `ORCHESTRATOR_HITL_CALLBACK_THREADS` | `8` | Width of the dedicated pool blocking human-in-the-loop callbacks run on. |

The full generated table is in
[Configuration Reference](../getting-started/configuration.md).
