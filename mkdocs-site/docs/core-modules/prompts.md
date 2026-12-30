---
title: Prompt Registry
description: Versioned prompt templates with labels, A/B selection, and tracing linkage
---

The `baselith/core/prompts` registry treats prompts as **versioned, content-addressed
artifacts** rather than strings scattered through the code. Register many
versions of a named prompt, point labels (`production`, `staging`) at a version,
render with variables, and run deterministic A/B experiments — all while
carrying the resolved name+version into traces so output can be grouped by the
exact prompt that produced it.

It complements the [prompt *builder*](chat.md) (`baselith/core/chat/prompt_engine.py`):
the builder assembles a prompt from layers and few-shot examples; the registry
*stores, versions, resolves, and renders* named templates.

## Concepts

- **`PromptVersion`** — one immutable version: `name`, `version`, `template`,
  `labels`, declared `variables`, and a content `checksum`.
- **Label** — a moving pointer (`production` → `name@2`) so callers resolve "the
  current production prompt" without pinning a version.
- **`RenderedPrompt`** — the rendered text plus `name`/`version`/`checksum` and
  the variables used; exposes `span_attributes()` for tracing.

## Registering & resolving

```python
from baselith.core.prompts import get_prompt_registry

reg = get_prompt_registry()
reg.register("greet", "Hello {{ name }}, welcome to {{ product }}.",
             version="1", labels={"production"}, variables=["name", "product"])
reg.register("greet", "Hi {{ name }}! ({{ product }})", version="2")

reg.get("greet")                      # latest registered → v2
reg.get("greet", version="1")         # explicit version
reg.get("greet", label="production")  # by label → v1
reg.promote("greet", "2", "production")  # move the label to v2
```

A promotion that changes which version a label points at is recorded on the
[audit trail](audit-trail.md#self-modification-self_modify) as
`self_modify.apply` (`action="prompt.promote"`) with the version it replaced
(`before`), the new one (`after`) and the actor: the user bound to the request,
or the `actor=` you pass (`"system:<component>"` for automation), with an
optional `reason=`. Promoting the version already in place writes nothing new.
A version registered with labels also moves them: `register(..., labels=...)`
and `PromptSynchronizer.push_version` record the same event (`details.via` says
which path) when a label that already pointed at another version is moved, and
record nothing for a label with no previous target, such as a catalog loaded at
boot. `register(..., audit_label_moves=False)` is for a caller that audits the
decision itself, as the automatic prompt tuner does. The durable promotion path
(`PromptSynchronizer.push_label`, used by the admin route) goes through the same
method; a label imported by the refresh loop from
another replica is not audited again, because that replica audited it.

## Rendering

Templates use `{{ variable }}` placeholders. Substitution is a **literal string
replacement** — there is no expression evaluation, attribute access, or
format-spec handling (unlike `str.format`/f-strings), so neither a template nor
a variable value can reach code execution or leak object internals. Missing
variables raise in strict mode (the default).

```python
rendered = reg.render("greet", {"name": "Gio", "product": "Baselith"}, label="production")
rendered.text                # "Hello Gio, welcome to Baselith."
rendered.span_attributes()   # {"prompt.name": "greet", "prompt.version": "1", ...}
```

### Online evaluation / tracing

Attach `rendered.span_attributes()` to the LLM call's OpenTelemetry span (or your
evaluation record). Traces and evals can then be sliced by `prompt.name` +
`prompt.version`, which is the basis for measuring a prompt change's effect in
production.

## A/B experiments

`select_variant` buckets a stable subject (tenant/user/session) across weighted
versions using the same deterministic hashing as
[feature flags](feature-flags.md) — the same subject always sees the same
variant, so an experiment is consistent per subject.

```python
variant = reg.select_variant("greet", subject=user_id, weights={"1": 50, "2": 50})
reg.render("greet", vars, version=variant.version)
```

[Catalog prompts](#packaged-catalog-prompts) can switch this on via env alone —
see [Env-driven A/B experiments](#env-driven-ab-experiments).

## File-based prompts

Keep prompts as reviewable, diff-friendly Markdown files with YAML front matter
and load a whole directory at startup:

```markdown
---
name: greet
version: "2"
labels: [production]
variables: [name, product]
---
Hello {{ name }}, welcome to {{ product }}.
```

```python
from baselith.core.prompts import get_prompt_registry, load_prompts_from_dir

load_prompts_from_dir(get_prompt_registry(), "prompts/")
```

Malformed files are logged and skipped — one bad file never blocks the rest.

**Env autoload:** set `BASELITH_PROMPTS_DIR=<dir>` and the global
`get_prompt_registry()` loads the catalog automatically on first use — no
wiring code needed per deployment.

**Trace linkage:** every `registry.render()` emits a `prompt.render <name>`
span carrying `prompt.name` / `prompt.version` / `prompt.checksum`, so LLM
spans in the same trace can be grouped by prompt version — the foundation of
online prompt evaluation and A/B analysis.

## Packaged catalog prompts

`baselith/core/prompts/catalog.py` generalizes the pattern pioneered by the
conversation system prompt (`baselith/core/chat/prompt.py`): the framework's own
hot-path prompts ship as Markdown catalog files under `baselith/core/prompts/catalog/`
(packaged in the wheel) and are served through the registry instead of
hardcoded `.format` strings — versioned, label-resolved, and traced.

```python
from baselith.core.prompts.catalog import resolve_catalog_prompt

prompt = resolve_catalog_prompt(
    "react_system",
    {"tool_descriptions": "- search: Search the web", "max_iterations": 5},
    fallback_template="Use at most {{ max_iterations }} tool calls.\n"
    "Available tools:\n{{ tool_descriptions }}",
)
```

`resolve_catalog_prompt(name, variables, *, catalog_file=None,
fallback_template=None, label="production", subject=None)` works as follows:

- **Seeding** — on first use, if nothing is registered under `name`, the
  packaged `<name>.md` file is parsed and put into the global registry. A
  deployment catalog (`BASELITH_PROMPTS_DIR`) or programmatic registration
  registers first and therefore **wins over the packaged default** — override
  a framework prompt by shipping a file with the same `name`.
- **Resolution** — an [env-configured A/B variant](#env-driven-ab-experiments)
  first (when weights are set for this prompt), then the `production` label,
  then latest registered version, then the caller's embedded
  `fallback_template` (registry unavailable / file missing). Without a
  fallback, failures propagate.
- **Provenance** — registry renders emit the `prompt.render` span, so LLM
  spans are attributable to the exact prompt name/version/checksum.

The framework prompts served from the catalog today:

| Prompt name | Call site |
|-------------|-----------|
| `react_system` | `baselith/core/reasoning/react.py` (text-parsing ReAct loop) |
| `react_native_system` | `baselith/core/reasoning/react_native.py` (native tool-calling loop) |
| `intent_classification` | `baselith/core/orchestration/intent_classifier.py` (`build_classification_prompt`) |
| `swarm_decomposition` | `baselith/core/orchestration/handlers/swarm_agents.py` (`build_decomposition_prompt`) |
| `tot_answer` | `baselith/core/reasoning/tot/answer.py` (final answer of a Tree-of-Thoughts search) |
| `loop_goal_hardening` | `baselith/core/loops/goal.py` (`harden_goal`, pre-flight goal questionnaire) |
| `user_memory_extraction` | `baselith/core/services/user_memory/extraction.py` ([User Memories](user-memories.md)) |
| `blind_selection` | `baselith/core/evaluation/blind_selection.py` (`select_blind`, [Evaluation › Blind selection](evaluation.md#blind-selection)) |
| `refinement_propose` | `baselith/core/optimization/refinement/stages.py` (`Author.propose`, [Optimization › Contrastive refinement](optimization.md#contrastive-refinement)) |
| `refinement_lens_procedure`, `refinement_lens_domain` | the same call site: the lens a proposal is written through, rendered into `refinement_propose` |
| `refinement_compose` | `baselith/core/optimization/refinement/stages.py` (`Author.compose`) |
| `refinement_reflect` | `baselith/core/optimization/refinement/reflection.py` (`reflect`) |

`react_system` and `react_native_system` both close with the same
untrusted-tool-output handling sentence as
[`UNTRUSTED_OUTPUT_SYSTEM_RULE`](orchestration.md#untrusted-output-envelope),
kept byte-comparable with the embedded fallback template in
`baselith/core/reasoning/react.py` / `react_native.py` so the packaged catalog prompt
and its code fallback never drift out of sync.

!!! note "Literal braces survive"
    Catalog templates use `{{ var }}` placeholders; the renderer matches
    **only** `{{ identifier }}`, so literal JSON examples in a prompt keep
    plain single braces (`{ "intent": ... }`) untouched — no doubling-up as
    with `str.format`.

### Env-driven A/B experiments

`resolve_catalog_prompt` folds the registry's [A/B selection](#ab-experiments)
into the catalog path, so a live experiment on a hot-path prompt needs **no
code change**. Set `BASELITH_PROMPT_VARIANTS_<NAME>` — the prompt name
uppercased, non-alphanumerics replaced by underscores — to a
`"version:weight,..."` string and the prompt resolves through `select_variant`
instead of the label path:

```bash
# 50/50 split of react_system versions 1 and 2, stable per tenant
BASELITH_PROMPT_VARIANTS_REACT_SYSTEM=1:50,2:50
```

The bucketing `subject` defaults to the ambient tenant
(`baselith.core.context.get_tenant_or_default()`) — each tenant sees one stable
variant — or pass `subject=` explicitly for user/session-level bucketing:

```python
prompt = resolve_catalog_prompt(
    "react_system",
    {"tool_descriptions": "- search: Search the web", "max_iterations": 5},
    subject="user-42",   # bucket per user instead of per tenant
)
```

The experiment path **fails back, never breaks serving**: a malformed weight
string and weights whose versions cannot be resolved in the registry are
logged (`prompt_variants_env_malformed` /
`prompt_variant_unresolved_falling_back_label`) and resolution continues down
the normal label path. Variant renders emit the same `prompt.render` span, so
traces slice by the exact version each subject received — the measurement side
of the experiment.

## Storage

`PromptStore` is a pluggable Protocol; `InMemoryPromptStore` is the default.
Beyond version put/get and label resolution, the store answers the
catalog-inspection queries the admin API needs: `names()` (registered prompt
names, first-registration order) and `labels(name)` (label → version mapping,
empty when none).

Reads stay in-memory in every configuration — rendering a prompt never does
I/O. Durability is layered *behind* the store by the synchronizer below, not
by swapping the store out.

## Durable catalog and cross-replica sync

The in-memory store makes runtime label promotion **replica-local**: a
`promote()` on one replica never reaches the others, so behind a 2+-replica
deployment "the production prompt" could differ per replica.
`PromptSynchronizer` (`baselith/core/prompts/sync.py`) closes that gap without
changing the registry's synchronous contract:

- **Writes** (`push_version` / `push_label`) go through a durable backend
  *and* the local registry store (write-through). A backend write error
  **raises** — the caller must know a promotion did not persist.
- **Reads** stay in-memory — zero per-render I/O.
- A per-replica **refresh loop** periodically imports versions and labels
  written elsewhere, so every replica converges within the refresh interval
  (default `30.0` s). The refresh is fail-open: a backend error logs
  (`prompt_sync_refresh_failed`) and the next tick retries. One row the local
  store rejects is skipped and logged (`prompt_sync_version_skipped`,
  `prompt_sync_label_skipped`) while the rest still import, and an error
  escaping a tick is logged (`prompt_sync_tick_failed`) without ending the
  loop.

`push_label` validates that `name@version` is registered locally and raises
`PromptNotFoundError` otherwise — a label can never point at a version the
catalog does not hold.

**A version is immutable.** `name@version` is the text every replica renders when
it resolves the version, and a label such as `production` may point at it. Writing
it again with the same text is a no-op; with other text, `register()` and
`push_version()` raise `PromptConflictError` and change nothing (the HTTP error
handler answers it as `409 conflict`; it is a `DuplicateRegistrationError`). The
backend enforces it across replicas, so a replica that has not refreshed yet is
stopped too: `PostgresPromptBackend` upserts with `... DO UPDATE SET description,
variables, metadata WHERE prompt_versions.template = EXCLUDED.template` and treats
a row it did not touch as the conflict. New text goes under a new version, then
`push_label` moves the label. Files loaded from `BASELITH_PROMPTS_DIR` and the
packaged catalog still seed the local store directly, as they are the deployment's
own files.

**Labels pushed with a version are persisted.** `push_version` writes each label in
`version.labels` to the backend after the version itself, so another replica, and
this one after a restart, resolves it; a backend error raises and leaves the
local registry as it was. A label that moves is audited as any promotion.

**Every change of the text behind a label leaves a record.** The records carry
checksums (`name@version#<checksum>`), never the text:

| When | Record |
| ---- | ------ |
| A write over an existing version with other text is refused | `self_modify.reject`, `action="prompt.content"`, `success=false`, `details.labels` names the labels that point at it |
| A refresh imports a version whose text differs from the one held locally and a label points at it (the backend wins, as before) | `self_modify.apply`, `action="prompt.content"`, actor `system:prompt-sync`; an unlabelled version is only logged (`prompt_content_changed`) |

`register()`, `push_version()` and `push_label()` take an optional `actor`
(`"system:<component>"` for automation; `None` takes the user bound to the request,
or marks the change unattributed) and `push_label()` a `reason`. The admin route
does not pass one yet, so its records carry the request's user when one is bound.

```python
from baselith.core.prompts.store_postgres import PostgresPromptBackend
from baselith.core.prompts.sync import PromptSynchronizer
from baselith.core.prompts.types import PromptVersion

backend = PostgresPromptBackend()
await backend.initialize()          # idempotent DDL

sync = PromptSynchronizer(backend=backend, interval_seconds=30.0)
await sync.start()                  # initial refresh + background loop

await sync.push_version(
    PromptVersion(name="greet", version="3", template="Hey {{ name }}!")
)
await sync.push_label("greet", "production", "3")   # durable promote
```

!!! info "Who creates the table"
    `initialize()` skips its DDL when `DB_RUNTIME_DDL` is off — the
    production default, where
    [migration 007](db.md#who-creates-the-schema) owns the
    schema and the runtime role holds no DDL rights. The call stays safe
    either way: with the gate off the table is expected to exist already.

`PostgresPromptBackend` (`baselith/core/prompts/store_postgres.py`) implements the
`PromptBackend` Protocol on two tables — `prompt_versions` (primary key
`(name, version)`) and `prompt_labels` (primary key `(name, label)`) — created
idempotently (`CREATE TABLE IF NOT EXISTS`) on `initialize()`, mirroring the
checkpoint store's approach. Any other durable backend can implement the same
four-method Protocol (`initialize` / `upsert_version` / `set_label` /
`fetch_all`); a backend for a store the core does not already speak belongs
in a plugin.

!!! note "Every call runs inside `system_tenant_scope()`"
    Prompts are **deployment-global**: neither `prompt_versions` nor
    `prompt_labels` carries a `tenant_id` column, and neither is covered by a
    row-level-security policy — there is no tenant this store could be
    attributed to. Under
    [`DB_RLS_ENABLED`](../advanced/multi-tenancy.md#system-tenant-scope),
    though, a pool checkout refuses a caller that bound no tenant at all —
    and the callers here are out of request by construction: the schema
    bootstrap, and `PromptSynchronizer.refresh` running on its background
    timer. So every `PostgresPromptBackend` method now wraps its query in
    [`system_tenant_scope()`](../advanced/multi-tenancy.md#system-tenant-scope).
    Unscoped, `refresh` raised `TenantContextError` into its own fail-open
    handler on every tick — prompt sync logged a warning and quietly never
    synced.

### Enabling it (env)

Prompt sync is **opt-in** and wired by the app lifespan
(`baselith.core.api._runtime_services` → `start_prompt_sync_from_env`), fail-open at
startup — a backend that cannot start logs a warning and the app boots with a
replica-local catalog:

```env
BASELITH_PROMPT_SYNC=postgres      # unset (default) = replica-local prompts
BASELITH_PROMPT_SYNC_INTERVAL=30   # refresh interval, seconds (default 30.0)
```

When enabled, the process-wide instance is reachable via
`baselith.core.prompts.sync.get_prompt_synchronizer()` (returns `None` when sync is
off) — which is how the admin API below decides whether writes are safe.

### Admin API (`/prompts`)

The `api_routers` plugin mounts an operator surface for the catalog
(`baselith/plugins/api_routers/routes/prompts.py`), protected by the same **admin HTTP Basic
Auth** as the admin dashboard. Reads always serve the local registry; the
write endpoints refuse with **503** when no synchronizer is configured,
because a promotion that silently stays replica-local is a footgun.

| Method & path | Description |
| ------------- | ----------- |
| `GET /prompts` | Names, versions and labels of every registered prompt (always local) |
| `POST /prompts/{name}/versions` | Register **and persist** a new version (`201`; `503` without sync) |
| `POST /prompts/{name}/labels/{label}` | Durable label promote (`404` unknown version; `503` without sync) |

```bash
curl -u admin:password http://localhost:8000/prompts

curl -u admin:password -X POST http://localhost:8000/prompts/greet/versions \
  -H "Content-Type: application/json" \
  -d '{"version": "3", "template": "Hey {{ name }}!", "variables": ["name"]}'

curl -u admin:password -X POST \
  http://localhost:8000/prompts/greet/labels/production \
  -H "Content-Type: application/json" \
  -d '{"version": "3"}'
```

A version registered here reaches every other replica on its next refresh
tick; the label promote is the runtime end of the same lever the
[env-driven A/B experiments](#env-driven-ab-experiments) pull at deploy time.
Endpoint details are in the
[REST API reference](../api/rest.md#prompt-catalog-administration).
