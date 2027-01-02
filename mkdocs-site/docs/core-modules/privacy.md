---
title: Privacy & Data-Subject Requests
description: GDPR access, portability, erasure, and retention across data providers
---

The `baselith/core/privacy` module is a **data-subject-request (DSR) framework** for the
GDPR Chapter III rights — access and portability (Art. 15/20), rectification
(Art. 16), erasure (Art. 17), restriction (Art. 18) and objection (Art. 21) —
plus storage limitation (Art. 5(1)(e)) and consent proof (Art. 7). It aggregates
personal data across pluggable providers so each subsystem owns its own data
while the framework orchestrates the request. Opt-in via `PRIVACY_ENABLED`.

## Model

A *subject* is an opaque `subject_id`; each provider decides how that maps to its
records (a user id, a conversation id, a tenant id, …) — the framework makes no
assumption about a single global identity scheme.

- **`DataProvider`** — a Protocol every personal-data store implements:
  `export(subject_id)` and `erase(subject_id) -> count`.
- **`RetentionProvider`** — an optional extension adding
  `purge_expired(older_than_seconds) -> count`.
- **`RectificationProvider`** — optional; `rectify(subject_id, corrections)`
  applies Art. 16 corrections and returns how many records changed.
- **`ScopedRectificationProvider`** — optional; `rectify_scoped(subject_id,
  corrections, *, tenant_id)` applies one provider-specific change in one tenant
  (see [Tenant-limited rectification](#tenant-limited-rectification)).
- **`RestrictionProvider`** — optional; `restrict(subject_id, restricted)`
  flags Art. 18 restriction. Restriction is *not* erasure: the data stays, but
  providers honouring the flag must stop processing beyond storage.

Rectification and restriction are checked at runtime, so an existing provider
keeps working unchanged and simply reports as **unsupported** for those rights.
That is deliberate: Art. 19 obliges the controller to communicate a
rectification to each recipient, which it cannot do for a store it does not know
failed. Unsupported providers are named in the report, never silently skipped.

- **`DataSubjectService`** — aggregates all registered providers and emits an
  audit log line (`AUDIT | PRIVACY | …`) per operation. One failing provider is
  recorded and **does not abort** the others. On erasure it is listed in
  `ErasureReport.failed` (and `complete` is `False`), never counted as zero
  records: a provider that could not erase still holds the subject's data, so
  the request must be retried for it. The `privacy.erase` audit event carries
  the same list.

## Registering a provider

Each subsystem registers its provider at startup:

```python
from baselith.core.privacy import register_data_provider, DictDataProvider

provider = DictDataProvider("feedback")   # or a real store-backed provider
register_data_provider(provider)
```

## Built-in providers

When `PRIVACY_ENABLED` is set **and** PostgreSQL is enabled, the `api-routers`
plugin auto-registers `PostgresDataProvider` (name `postgres`) at startup — so
export/erasure/retention touch the relational store out of the box, no manual
wiring needed.

- **Subject mapping** — the `subject_id` is matched against
  `interactions.user_id`; export/erasure cover a subject's interactions and the
  feedback attached to them (children deleted first, FK-safe).
- **Tenant-scoped** — every query is bound to the active tenant
  (`get_tenant_or_default()`), so one tenant's admin can never reach another
  tenant's rows.
- **Retention** — sweeps purge expired `interactions`/`feedback` plus
  `chat_feedback` across **all tenants** (storage-limitation is a global
  data-lifecycle policy; only subject export/erasure are tenant-scoped).
  `chat_feedback` is conversation-keyed (no `user_id`), so it participates in
  retention only — not subject export/erasure.

The same plugin registers `RunStateDataProvider` (name `run_state`) whenever
`PRIVACY_ENABLED` is set, **with or without Postgres**: it follows the configured
checkpoint backend (`ORCHESTRATOR_CHECKPOINT_BACKEND`: Postgres, a SQLite file or
memory). It exports and erases the durable run state of a subject:

- **Subject mapping** — nothing in the checkpoint tables is a user column. A run's
  own document records who it is for, and the provider reads two places:
  `inputs._principal.user_id` (the authenticated identity bound when the run
  started) and `inputs.user_id` (a `user_id` the caller's context carried). Tenant
  scoping is the same as `PostgresDataProvider`.
- **Erasure** — the subject's runs from `agent_checkpoints`, every snapshot of them
  in `agent_checkpoint_history`, and the `tool_invocations` rows of those runs
  (Postgres only). The ledger rows go **first**, because the runs are how a retry
  finds them: a failure part-way leaves the request retryable rather than leaving
  rows nothing can name.
- **Export** — each run's id, status, query, intent, answer, error and timestamps
  (at most 1000 runs, with `truncated: true` beyond that). Step results and tool
  outputs are erased with the run but not exported.
- A store that cannot erase by subject (a custom one) raises, so the service lists
  the provider under `failed` instead of reporting a clean zero.
- **Retention** — the provider is also a `RetentionProvider`: when
  `PRIVACY_RETENTION_DAYS` is set, finished (`completed` / `failed`) runs, their
  history snapshots and completed tool-ledger rows older than the horizon are
  deleted with the interactions (the query, tool results and answer a run keeps
  are personal data, and used to outlive the horizon). A run that is `running` or
  `awaiting_approval`, or a fork not started yet, is never touched, whatever its
  age. The in-memory and SQLite
  stores cannot purge and simply keep their runs. **Behaviour change:** a
  deployment that already sets `PRIVACY_RETENTION_DAYS` now trims its run state
  too; one that does not is unaffected.
- **Export reads in bulk** — the runs of a subject are loaded 100 to a statement
  (`load_many`) instead of one query per run (up to 1,000), and the export reads
  the replica when `DB_REPLICA_URL` is set (the erasure's lookups never do).

Independently of any plugin, the application startup
(`start_regulatory_subsystems`, via `register_memory_provider`) registers
`AgentMemoryDataProvider` (name `agent_memory`,
`baselith/core/privacy/memory_provider.py`) when `PRIVACY_ENABLED` is set **and**
memory persistence is on (`MEMORY_PERSISTENCE_ENABLED`, default on). With
`CHAT_LONG_TERM_MEMORY_ENABLED` the orchestrator writes one item per exchange —
the question and the answer, verbatim — into the `agent_memory` collection of the
vector store; without this provider an export or an erasure reported a complete
result while that log stayed behind. It follows whichever vector backend is
configured, Qdrant or pgvector.

- **Subject mapping** — the `subject_id` is matched exactly against
  `memory_scope == "user:<subject_id>"`, the owner the orchestrator stamps for an
  authenticated caller. An anonymous caller's items carry `conversation:<id>`, an id
  the *client* chose, so nothing ties them to a person: they are unreachable by a
  subject request (a tenant purge removes them), the same class as a run with no
  recorded user. Items with no `memory_scope` are shared tenant knowledge and are
  never touched.
- **Tenant-scoped** — every read and the delete are bound to the ambient tenant,
  the one the vector service itself applies, so one tenant's admin never reaches
  another tenant's items.
- **Export** — `{"memories": [...], "truncated": bool}`; each record carries the
  point `id`, `document_id`, `chunk_index`/`chunk_count` (a long exchange is stored
  as several points), `type`, `kind`, `content`, `created_at` and the remaining
  payload as `metadata`. At most 1000 points, with `truncated: true` beyond that.
  An absent collection is an empty export.
- **Erasure** — the points are counted, deleted by exact `memory_scope` and tenant,
  and the collection's search cache is invalidated so a deleted memory is not
  recalled from it. The count is of points, not of exchanges. An unreachable vector
  store raises, so the service lists the provider under `failed` (and an export
  shows `{"error": "export_failed"}`) instead of reporting `0`. A write still in
  flight when the erasure runs can land after it; erase once the user's requests
  have drained.
- **The scroll filter is typed.** The Qdrant provider's `scroll` merges the tenant
  condition into a `Filter` it is given and replaces anything else with the tenant
  condition alone, so a dict filter is silently dropped there and a "scoped" read
  returns the whole tenant. The provider builds a typed `Filter` whenever
  `qdrant_client` is installed (a dict only without it, where Qdrant cannot be the
  backend; pgvector accepts either), and re-checks the scope and tenant of every
  point it reads before exporting or counting it, so a backend that ignores the
  filter cannot widen the answer.
- **Not offered** — retention (the sweep is cross-tenant and the vector service's
  scroll is not), rectification, restriction and tenant-limited export (the vector
  service has no payload update). The service reports a provider lacking an
  optional right as unsupported or skipped rather than hiding it.
- **Behaviour change.** A deployment that already sets `PRIVACY_ENABLED=true` and
  runs chat memory now sees `agent_memory` in its export bundles and erase reports,
  and an unreachable vector store appears as a failed provider. That is the
  corrected outcome of a provider that was missing, not a new failure.

### `UserMemoryDataProvider` (name `user_memories`)

Registered with `PRIVACY_ENABLED` when [user memories](user-memories.md) are on, or
Postgres is (rows outlive the feature's switch). It exports, erases, restricts and applies
retention. A restriction is kept apart from the user's own pause, so neither lifts the
other. An erasure removes both, and leaves the moment it happened for two days, so that a
message still being read is not stored after it.

## Erasure coverage

What `erase_subject` and the tenant purge actually reach, so a clean report is
not read as more than it is.

| Store | Subject erasure | Tenant purge | Note |
| ----- | --------------- | ------------ | ---- |
| `interactions`, `feedback` | yes (`user_id`) | yes | `postgres` provider |
| Consent log | yes | **no** (reported) | keyed by subject, not swept by tenant |
| `agent_checkpoints`, `agent_checkpoint_history` | yes, runs that recorded a user | yes (`tenant_id`; the history column is migration 017) | `run_state` provider |
| `tool_invocations` | yes, through the runs found | yes | the ledger has a `run_id`, no user |
| SQLite checkpoint file | yes, runs that recorded a user | **no** (reported) | the purge reads Postgres tables |
| In-memory checkpoint store | this process only | **no** (reported) | one store per worker |
| `user_memories`, `user_memory_settings` | yes (`user_id`) | yes | `user_memories` provider; the tenant's own switch goes with the tenant purge |
| `chat_feedback` | no (conversation-keyed) | yes | retention sweeps it |
| Chat-history cache | **no** | Redis keyspace yes; local cache **no** (reported) | see below |
| Data-subject request register | no | **no** (reported) | kept as accountability evidence (Art. 12(3)) |
| Audit trail | no | **no** (reported) | append-only by design; `AUDIT_RETENTION_DAYS` governs it |
| pgvector / Qdrant points, `agent_memory` collection | yes, items of a `user:` scope | yes (`delete_by_filter` on `tenant_id`) | `agent_memory` provider; a failure **blocks** the purge |
| pgvector / Qdrant points, `conversation:` scope and every other collection | **no** (a client-chosen conversation id names no subject) | yes (`delete_by_filter` on `tenant_id`) | a failure **blocks** the purge |

The honest gaps:

- **A run with no recorded user is unreachable by a subject request.** The tables
  have no subject column and none is invented; such a run leaves with the tenant
  purge. A tool-ledger row whose run is already deleted cannot be traced to anyone
  and is only bounded by the ledger's own retention (`purge_completed_before`).
- **The chat-history cache is not erased per subject.** Its key is
  `"<user>:<conversation_id>"`, but the Redis backend stores a SHA-256 digest of
  it (nothing to match a user against) and the local backend lives in each worker's
  memory, where one worker cannot reach another. Entries expire after
  `CHAT_MEMORY_TTL` (default one hour); a tenant purge drops the tenant's whole
  Redis keyspace.
- **Run state is kept until a horizon is set.** Without `PRIVACY_RETENTION_DAYS` or
  `RETENTION_CHECKPOINT_DAYS`, finished checkpoints stay until erased per subject or
  per tenant.
- **A run still executing re-persists its in-memory state** at its next step, after
  an erasure. Erase once the run is finished or cancelled.

`purge_tenant_data()` returns the same `{table: rows}` map as before (a
`TenantPurgeResult`, a `dict` subclass), and its `.unreachable` attribute names,
for the deployment as configured, each store above marked *reported* that this
deployment actually runs, with the reason. `result.to_dict()` gives
`{"deleted": ..., "unreachable": ...}`. An empty `unreachable` means nothing this
code knows of was missed, not that no other store exists. A blocked purge
(`TenantPurgeBlockedError`) carries the same map. A tenant with a
[destruction hold](#destruction-holds) is not purged at all.

## Retention enforcement (Art. 5(1)(e))

Retention is not just available on demand — it is **enforced** by a background
sweep when `PRIVACY_RETENTION_DAYS > 0` (and `PRIVACY_ENABLED`). The lifespan
constructs `RetentionScheduler(retention_days * 86400)` — the horizon is
converted to **seconds**, matching `purge_expired(older_than_seconds)` — and
the scheduler runs that sweep once shortly after startup, then daily
(`interval_seconds=86400`); sweep failures are logged and never kill the
loop. With `PRIVACY_RETENTION_DAYS=0` (the default) nothing runs — retention is
opt-in. Deployments preferring external orchestration can instead leave the
scheduler off and drive `POST /privacy/retention/sweep` from a cron job.

### Every delete is a bounded batch

Each retention delete (`feedback`, `interactions`, `chat_feedback`) runs through
`baselith.core.db.batched_delete.delete_in_batches`: statements of at most
`RETENTION_DELETE_BATCH_ROWS` rows (default 5,000), one commit each, until a batch
comes back short. A single `DELETE` over a large backlog used to run past
`DB_STATEMENT_TIMEOUT_MS`, get cancelled, and leave the next run to start from
nothing; now every batch that committed stays committed and a cancelled or failed
sweep resumes where it stopped. Feedback is still removed before its parent
interaction.

### Runtime-state retention (`RETENTION_*_DAYS`)

The durable runtime tables only ever grow: a finished checkpoint, an A2A task, a
webhook delivery or a tool-ledger row stays until someone deletes it. Their
retention is **opt-in** and independent of the personal-data horizon above: every
`RETENTION_*_DAYS` defaults to `0` (keep forever, exactly as before), and at boot a
`runtime_state_grows_without_bound` **warning** names the tables of the subsystems
the deployment actually runs on Postgres that nothing trims.

| Variable | Deletes | Never deletes |
| --- | --- | --- |
| `RETENTION_CHECKPOINT_DAYS` | `completed` / `failed` checkpoints not updated for N days, **with** their history snapshots (one statement) | `running`, `awaiting_approval`, a run whose lease has not run out |
| `RETENTION_TOOL_LEDGER_DAYS` | `completed` ledger rows older than N days (keep it above the task queue's redelivery window) | `in_flight`, `failed` |
| `RETENTION_WEBHOOK_DELIVERY_DAYS` | `success` / `failed` delivery records older than N days | `pending` deliveries |
| `RETENTION_A2A_TASK_DAYS` | `completed` / `canceled` / `failed` / `rejected` tasks not updated for N days | `submitted`, `working`, `input-required`, `auth-required`, `unknown` |
| `RETENTION_WEBHOOK_OUTBOX_DAYS` | `dead` outbox entries older than N days | `pending` (delivered ones are removed on delivery) |
| `USER_MEMORY_RETENTION_DAYS` | [user memories](user-memories.md) not said again for N days (default 180, never 0; only while `USER_MEMORY_ENABLED`) | those of a person under a destruction hold |
| `RETENTION_DELETE_BATCH_ROWS` | rows per `DELETE` statement of **every** sweep above and the privacy and tenant-purge ones (default 5,000) | |

What a [destruction hold](#destruction-holds) covers stays too, whatever its age.

The defaults above are those of the code. The production templates
(`configs/.env.production` and the Helm values) set `RETENTION_CHECKPOINT_DAYS` and
`RETENTION_TOOL_LEDGER_DAYS` to `90`. Set `0` there to keep everything.

Terminal states are named positively in each statement, so a state added later
is kept until someone decides it is finished. The same `RetentionScheduler`
(`baselith.core.privacy.scheduler`) runs both sweeps once a day: it starts when
the privacy horizon *or* any `RETENTION_*_DAYS` is set, or `USER_MEMORY_ENABLED` is, runs the privacy
sweep only when its horizon is on, and the runtime sweep
(`baselith.core.privacy.runtime_retention.sweep_runtime_retention`) as the `system`
maintenance identity. One failing table is recorded and does not stop the others; a
backend that cannot purge (memory/SQLite checkpoints, the in-memory webhook
store) is reported as skipped, not failed.

### The sweep runs as the system tenant

Retention is deployment-wide: it deletes expired rows of every tenant. A
background task has no request tenant, and under `DB_RLS_ENABLED=true` an
unbound checkout is refused (`TenantContextError`), so the scheduler runs each
sweep inside `system_tenant_scope()` — the same scope the crash-recovery sweep
and the other maintenance loops use. The route enters it too, **after** the
platform-credential check (so a credential bound to another tenant never
reaches it) and after the horizon is validated; before, it ran as the caller's
tenant and under RLS reached only the platform tenant's rows although it was
documented as deployment-wide. The sweep's own audit record therefore carries
tenant `system`, the identity it acted as.

### A sweep that could not purge is a failed sweep

A provider that raises no longer disappears into "purged 0". It does not stop
the others, but `RetentionReport.failed` names it (provider to exception
*class*; the message can quote a row and stays in the server log), and
`report.complete` is false. Then:

- the service logs `AUDIT | PRIVACY | retention sweep FAILED …` at **error**
  level (and `privacy_purge_provider_failed` per provider);
- the `privacy.retention` audit event has `success=false` and
  `details.failed`;
- the scheduler logs `privacy_retention_sweep_failed` instead of
  `privacy_retention_sweep_done`;
- the route answers `500` with `code: retention_sweep_failed`, naming the
  providers and how many records the others purged;
- `mas_privacy_retention_sweeps_total{outcome}` counts `ok`, `failed` and
  `error` (the sweep itself raised). Alert on anything but `ok`: a retention
  sweep that silently does nothing leaves expired personal data stored.

### Indexes the sweep depends on

Every sweep filters on `timestamp` alone, so each purged table needs a btree
whose **leading** column is `timestamp` — a composite that merely ends in
`timestamp` cannot serve the predicate:

| Table | Index | Created by |
| --- | --- | --- |
| `interactions` | `idx_interactions_timestamp` on `(timestamp)` | migration `005_retention_timestamp_index` (also in `baselith/core/storage/postgres.py` schema init) |
| `feedback` | `idx_feedback_interaction_id` on `(interaction_id)` — serves the `interaction_id IN (SELECT ...)` delete | migration `003_interactions_feedback_indexes` |
| `chat_feedback` | `idx_chat_feedback_timestamp` on `(timestamp DESC)` | migration `001_initial_schema` |

Without `idx_interactions_timestamp` the sweep sequentially scans the whole
`interactions` table on every run. On a large, live table you may prefer to
build it out of band before deploying:

```sql
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_interactions_timestamp
    ON interactions(timestamp);
```

The migration uses a plain `CREATE INDEX IF NOT EXISTS` (it runs inside
Alembic's transaction, where `CONCURRENTLY` is not legal), so it becomes a
no-op once the index exists.

## Operations

```python
from baselith.core.privacy import get_data_subject_service

svc = get_data_subject_service()

bundle = await svc.export_subject("subject-123")   # Art. 15/20 access, portability
report = await svc.erase_subject("subject-123")    # Art. 17 erasure
sweep  = await svc.purge_expired(30 * 86400)       # Art. 5(1)(e) retention
# Deployment-wide: call it inside system_tenant_scope() under RLS, and check
# sweep.complete / sweep.failed (a provider that raised is NOT "purged 0").

# Art. 16 — correct inaccurate data across providers.
fixed = await svc.rectify_subject("subject-123", {"email": "new@example.test"})
print(fixed.unsupported)     # providers that hold data but cannot rectify it

# Art. 18 — restrict (or release) processing without erasing.
await svc.restrict_subject("subject-123")
await svc.restrict_subject("subject-123", restricted=False)

# Art. 21 — record an objection and apply its outcome.
objection = await svc.record_objection("subject-123", processing="profiling")
print(objection.outcome)     # ObjectionOutcome.UPHELD -> processing restricted
```

### Objections have two regimes

Art. 21(1) lets the controller continue if it demonstrates **compelling
legitimate grounds** overriding the subject's interests — pass
`override_grounds=` and the objection is recorded as `OVERRIDDEN` with those
grounds on the record. Art. 21(2)/(3) admits no such override for **direct
marketing**: `direct_marketing=True` is always upheld, any grounds passed are
discarded, and the attempt is logged.

## Destruction holds

A regime can oblige an institution to keep what it holds while a request about
that data is open. Erasure and retention destroy data, so both ask the same
question first: *is anything held?* Core keeps no hold and does not know why one
exists; whatever tracks the requests registers a **source** and the privacy
subsystem consults it.

```python
from baselith.core.privacy import (
    DestructionHold, HoldQuery, register_hold_source, unregister_hold_source,
)

async def my_holds(query: HoldQuery) -> list[DestructionHold]:
    return [DestructionHold("h-1", "tenant-a", "subject-123", "records.inspection")]

register_hold_source("my-plugin", my_holds)      # at initialize
unregister_hold_source("my-plugin")              # at shutdown
```

`active_holds(tenant_id=..., subject_id=...)` asks every source and answers with
one of three statuses, and the difference between them is the point:

| Status | Meaning | What the caller does |
| ------ | ------- | -------------------- |
| `NONE` | no source is registered | proceeds exactly as it did before this seam existed |
| `OK` | every source answered | honours `report.holds` |
| `UNAVAILABLE` | a source is registered and raised or timed out | treats **everything** as held |

- **`erase_subject` stops before any provider is reached** when the subject is
  held or the holds cannot be read. The `ErasureReport` has `held` (the hold
  references), `hold_check_failed` and `deferred`, `erased` is empty and
  `complete` is false. The deferral is audited as `erase_deferred`, unsuccessful.
  Callers that serialise the report must carry these fields: a deferred erasure
  that reads `erased: {}, failed: []` looks like "nothing was held".
- **Every retention sweep leaves out what is held**, inside the `DELETE` itself:

    | Rows | Kept while |
    | --- | --- |
    | `interactions` and their `feedback`, user memories | the person they name is held |
    | finished runs and their history | the person who started the run, or the user it was about, is held |
    | tool ledger | the run of the row is held, or is already gone while its tenant has a hold |
    | rows that name nobody: `chat_feedback`, A2A tasks, webhook deliveries and outbox, online evaluation results, an interaction or a run without a user | their **tenant** has any hold |

    A row that names nobody may be about the person held, and nothing in it can
    say otherwise, so it waits. The next sweep after the release deletes it. When
    the holds cannot be read nothing is deleted and the sweep reports the table or
    provider in `failed` (online evaluation:
    `mas_eval_online_failures_total{stage="retention"}`). The holds are read when a
    sweep starts on a table.
- **A tenant purge stops** when the tenant has any hold, or when the holds cannot be
  read: `purge_tenant_data` deletes nothing and raises `TenantPurgeHeldError`, with
  the references in `hold_ids`.
- **Your own `RetentionProvider`** has to do the same. `await held_keys()` returns
  what to compare with (`tenant || chr(31) || subject`, and `tenant || chr(31)` for a
  row that names nobody) and raises `HoldsUnavailableError` when a source does not
  answer, which the sweep reports in `failed`:

    ```python
    from baselith.core.privacy import held_keys

    keys = await held_keys()  # before the first delete
    # DELETE ... WHERE ... AND NOT (tenant_id || chr(31) || user_id = ANY(%s))
    ```

- Not covered: the audit trail, which holds references rather than content and is
  trimmed as a chain, and what expires by itself (Redis keys, in-process memory).
- A source is given at most `SOURCE_TIMEOUT_SECONDS` (10) to answer.

## Tenant-limited export

`DataProvider.export` answers for a subject everywhere the provider holds them,
which for a deployment with several institutions is every institution. A request
an institution answers for its own records must not carry another's.

A provider that can limit itself implements `ScopedExportProvider`:

```python
async def export_scoped(self, subject_id, *, tenant_id, categories=None): ...
```

`DataSubjectService.export_subject_scoped(subject_id, tenant_id=..., categories=...)`
asks only those providers, passing the tenant explicitly (never the ambient
request tenant: the caller may be a platform operator acting for an institution).
A provider that cannot limit its export is **not asked** and is listed in
`SubjectExport.skipped`, so the gap is visible instead of reading as "nothing
held". The audit record is `export_scoped`, with the tenant.

## Tenant-limited rectification

`RectificationProvider.rectify` applies one flat `corrections` map to every
record a provider holds for the subject, in every tenant. A correction an
institution *decides* for its own records is narrower: it names one record and a
change that only one provider understands.

A provider that can apply such a change implements
`ScopedRectificationProvider`:

```python
async def rectify_scoped(self, subject_id, corrections, *, tenant_id) -> int: ...
```

`DataSubjectService.rectify_subject_scoped(subject_id, {provider: change}, tenant_id=...)`
addresses providers **by name** with their own change; the providers not named
are not part of the decision and are left alone. The tenant is passed
explicitly, never read from the request. In the returned `RectificationReport`:

- `rectified[name]` is how many records the provider changed;
- `unsupported` lists a named provider that is not registered or cannot limit
  itself to a tenant: the change was **not** made;
- `failed` lists one that raised. It is never reported as `0`, because "nothing
  needed changing" and "could not change it" are different answers.

`complete` is true only when neither list has an entry. The audit record is
`rectify_scoped`, with the tenant and the **field names** of each change, never
their values (a corrected value is the personal data itself).

`rectify_subject` (the flat Art. 16 path) now also fills `failed`: a provider that
raised keeps its `0` in `rectified`, as before, and is named in `failed`.

## Consent (Art. 7)

Where consent is the lawful basis, Art. 7(1) puts the burden of proof on the
controller. A boolean column set at signup proves nothing; a record of *what*
was consented to, *when*, against *which notice version*, captured *how*, does.

```python
from baselith.core.privacy import get_consent_service

consent = get_consent_service()
await consent.grant("subject-123", "marketing", notice_version="v3",
                    evidence="signup-form")
await consent.has_consent("subject-123", "marketing")     # True
await consent.withdraw("subject-123", "marketing")        # Art. 7(3)
await consent.active_purposes("subject-123")              # []
```

Withdrawal **appends** rather than deletes: it operates for the future and must
not call into question the lawfulness of processing that already happened
(Art. 7(3)). `history()` returns the full chain — the Art. 7(1) proof. The
latest record for a purpose wins, so a re-grant restores consent without
rewriting history.

The `evidence` text stays in the consent record, where an erasure reaches it.
The `privacy.consent` audit event for a grant carries `evidence_sha256`, the
digest of that text, instead of the text: the trail shows which evidence a
grant rested on, and free text that may name the person does not outlive the
erasure for as long as the trail is retained.

Consent is **tenant-scoped**. Subject ids are only unique inside a tenant, so
every record carries the `tenant_id` of the request that wrote it, and every
read, withdrawal, export and erasure sees only the current tenant's records:
the store files them under `subject_key(subject_id)` — the bare id in the
`default` tenant (so records from before scoping still read back), and
`<tenant>\x1f<subject>` elsewhere. A subject id with a control character is
refused (`ValueError`; `422` at the HTTP routes), since it could otherwise
spell another tenant's key.

Set `PRIVACY_CONSENT_DB_PATH` in production. The default in-memory store
disappears on restart, and Art. 7(1) asks the controller to demonstrate consent
*later*, when challenged — a proof that does not survive a deploy is not proof.
The durable store orders records by sequence rather than timestamp, so a grant
and a withdrawal recorded inside the same clock tick still read back in the
order they happened; that pair is exactly the one whose order decides whether
consent is currently in force. `SQLiteConsentStore` runs each of `append()`,
`for_subject()` and `drop_subject()` in a single `asyncio.to_thread` hop that
covers lock, statement, fetch and record rehydration, so a consent write on the
request path does not block the event loop.

Consent records are themselves personal data, so `ConsentService` implements the
`DataProvider` protocol and is attached to the data-subject registry
**automatically at startup** whenever `PRIVACY_ENABLED` is set
(`baselith.core.api.startup_checks.register_consent_provider`, part of
`start_regulatory_subsystems`). Without that wiring an access or erasure request
would complete successfully while leaving the consent log untouched — a gap that
reads as compliance.

Registration is keyed by provider name, so it is idempotent and a later call
replaces the entry with the current service rather than leaving a stale one
behind. Embedders that build their own application lifecycle instead of using
the framework's can do the same by hand:

```python
from baselith.core.privacy import get_consent_service, register_data_provider

register_data_provider(get_consent_service())
```

## Automated decisions (Art. 22)

Art. 22(1) is a **prohibition with three exceptions**, not a disclosure duty: a
data subject has the right not to be subject to a solely automated decision
producing legal or similarly significant effects, unless it is necessary for a
contract, authorised by law, or based on explicit consent. On the contract and
consent grounds Art. 22(3) then requires at minimum the right to obtain **human
intervention**, to **express a point of view**, and to **contest** the decision.

```python
from baselith.core.privacy import (
    Art22Ground, AutomatedDecisionActivity, get_automated_decision_registry,
)

get_automated_decision_registry().register(
    AutomatedDecisionActivity(
        name="credit pre-screening",
        ground=Art22Ground.CONTRACT,
        human_intervention_channel="Reply to the decision email; an underwriter reviews.",
        express_view_channel="Free-text field on the appeal form.",
        contest_channel="Appeal form, 10 working-day SLA.",
        logic_explanation="Weighted score over income, obligations and history.",
        significance_and_consequences="A negative score delays the application "
                                      "pending manual review; it never rejects alone.",
    )
)
```

Both conditions must hold for the article to bite: `solely_automated` **and**
`legal_or_significant_effect`. Set either to false — because a competent human
actually decides, or because the effect is trivial — and the activity drops out
of scope, though Art. 13/14 transparency may still apply.

This is a **declaration, not a detector**. Whether a decision "significantly
affects" someone is a legal judgement about consequences, not a runtime
property. What the record buys is that the judgement was made, written down, and
can be audited: `registry.non_compliant()` lists in-scope activities whose
safeguards are missing, and `subject_information()` renders the Art. 15(1)(h)
disclosure to hand a data subject on request.

Set `PRIVACY_AUTOMATED_DECISIONS_DB_PATH` in production, for the same reason as
the consent log: this record *is* the evidence that the Art. 22(3) safeguards
exist and where a data subject reaches them — and unlike consent, that question
is usually asked months later, by a supervisory authority.

The legal-authorisation ground is treated differently on purpose: its safeguards
come from the authorising law, which this module cannot verify, so it records
the ground rather than demanding its own three channels.

## Request register (Art. 12(3))

`DataSubjectService` *carries out* a right. The register
(`baselith.core.privacy.requests`, `DsrRequestService`) answers what an authority
opens with: **was each request answered within a month?**

Art. 12(3) requires an answer "without undue delay and in any event within one
month of receipt", extendable by two further months where necessary given the
complexity and number of requests, **the person being told of the extension
within the first month, with the reasons**. Art. 12(4): when the controller does
not act, it tells the person within the same month the reasons and that they may
complain to an authority and seek a judicial remedy.

```python
from baselith.core.privacy import DsrRequestType, get_dsr_request_service

register = get_dsr_request_service()
request = await register.receive(
    DsrRequestType.ACCESS, "user-17", received_at=arrived_on_friday, channel="email"
)
await register.extend(request.id, "a very large mailbox")   # counts only if told in time
await register.fulfil(request.id)                            # or refuse(request.id, reasons)
```

The register is **conservative on purpose**:

- The month is a **calendar month** (31 January → 28 February), and a valid
  extension is three calendar months from receipt, counted in one step (31
  January → 30 April), not three repeated single months.
- The clock runs **from receipt**: pass the day the request reached the
  organisation, not the day somebody typed it in.
- A **stated instant is checked** (`received_at`, `at`, `notified_at`,
  `answered_at`): it must carry a timezone, must not lie in the future (five
  minutes of clock skew are tolerated) and, for every step after receipt, must
  not precede the request's `received_at`. Otherwise the step raises
  `DsrRequestError` and changes nothing. Stating a *past* instant stays
  possible: a letter answered on Friday may be entered on Monday.
- Asking for proof of identity (Art. 12(6)) is **recorded but does not stop the
  clock**: the register shows the strictest deadline. Someone relying on
  suspension can read the recorded dates.
- An extension counts only if the person was told **within the first month**
  (`extension_valid`); one noted later is recorded and moves nothing.
- Extending and refusing both require **reasons**; an answered request is
  closed.

It holds an opaque `subject_ref` and metadata, never the request's content. The
`title` it exposes (to dashboards, logs and the event bus) names the kind of
request and a short id, never the person. Every step is a `privacy.request`
audit record naming the request id; `details.at` carries the instant the step
is dated, next to the record's own timestamp of when it was entered, so a
back-dated entry is there to be seen. It exposes `milestones` and
`overdue_milestones` shaped like the incident services', with a
`DsrMilestoneKind.RESPONSE` milestone, so a deadline timeline treats it like any
other running clock. Durable with `PRIVACY_DSR_REQUESTS_DB_PATH`; in memory
otherwise, which forgets every open request, and its clock, on restart.

## Admin API

When `PRIVACY_ENABLED` is set, the `api-routers` plugin mounts an admin DSR API
at `/privacy`, gated by the `privacy:manage`
[capability scope](auth.md#capability-scopes-fine-grained-authorization):

| Method & path                 | Purpose                              |
| ----------------------------- | ------------------------------------ |
| `GET /privacy/providers`      | List registered data providers       |
| `POST /privacy/export`        | Export all data for a subject        |
| `POST /privacy/erase`         | Erase all data for a subject         |
| `POST /privacy/retention/sweep` | Purge records older than N days (N ≥ 1). Deployment-wide, so limited to platform-level credentials (the tenant named by `PLATFORM_TENANT_ID`, `default` unless set): a credential bound to another tenant gets `403` whatever its scopes. Runs as the `system` tenant, so it reaches every tenant's rows under RLS. `202` when every provider answered; `500` (`code: retention_sweep_failed`, naming the providers) when one could not purge |
| `POST /privacy/rectify`       | Correct a subject's data (Art. 16); providers that cannot rectify are listed in `unsupported`, one that raised in `failed` |
| `POST /privacy/restrict`      | Restrict or release processing (Art. 18) |
| `POST /privacy/object`        | Record an objection (Art. 21); a direct-marketing objection is always upheld |
| `GET /privacy/consent/{subject_id}` | Active purposes and the consent proof chain (Art. 7(1)) |
| `POST /privacy/consent/grant` | Record a consent (`201`) |
| `POST /privacy/consent/withdraw` | Withdraw a consent (Art. 7(3)); appends a record, `404` without an active consent |

Every request is audit-logged with the subject id and affected record counts.

## Configuration

| Variable                 | Default | Description                              |
| ------------------------ | ------- | ---------------------------------------- |
| `PRIVACY_ENABLED`        | `false` | Enable the DSR subsystem and admin API   |
| `PRIVACY_RETENTION_DAYS` | `0`     | Retention horizon in days; `>0` starts the background sweep (0 = no auto-purge) |
| `PRIVACY_DSR_REQUESTS_DB_PATH` | `None` | Path of the durable request register (`SQLiteDsrRequestStore`, Art. 12(3)); unset keeps the in-memory store, which forgets open requests on restart |
| `PRIVACY_CONSENT_DB_PATH` | `None` | Path of the durable Art. 7 consent log (`SQLiteConsentStore`); unset keeps the in-memory store |
| `PRIVACY_AUTOMATED_DECISIONS_DB_PATH` | `None` | Path of the durable Art. 22 register (`SQLiteAutomatedDecisionStore`); unset keeps the in-memory store |

Runtime-state retention has its own variables (`RETENTION_CHECKPOINT_DAYS`,
`RETENTION_TOOL_LEDGER_DAYS`, `RETENTION_WEBHOOK_DELIVERY_DAYS`,
`RETENTION_A2A_TASK_DAYS`, `RETENTION_WEBHOOK_OUTBOX_DAYS`, all default `0`, and
`RETENTION_DELETE_BATCH_ROWS`, default `5000`): see
[Runtime-state retention](#runtime-state-retention-retention__days).

Each of the three SQLite files is set to `0600` (owner-only) when its store
opens it, whatever the process umask says.

!!! note "Wiring real stores"
    The relational store is wired by default via `PostgresDataProvider` (see
    [Built-in providers](#built-in-providers)). `DictDataProvider` (in-memory)
    remains the reference implementation used in tests. Chat memory in the vector
    store is wired through `AgentMemoryDataProvider` (see
    [Built-in providers](#built-in-providers)). Other stores — cache (Redis), the
    memory hierarchy — register against the same Protocol; their subject-identity
    mapping is a per-store decision and is not yet wired.
