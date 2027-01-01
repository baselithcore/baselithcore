# Database Layer

<!-- markdownlint-disable MD046 -->

The `baselith/core/db/` module manages persistent feedback and interaction data and
owns the shared PostgreSQL connection pools (sync and async). It exposes a
**function-based API** built on `psycopg` 3 — there are no repository
classes here.

## Module Structure

```txt
baselith/core/db/
├── connection.py     # Sync + async connection / cursor helpers and pool management
├── _pool_check.py     # RecentUseCheck: skip the liveness probe for just-returned connections
├── batched_delete.py  # delete_in_batches: a sweep as bounded, separately committed DELETEs
├── session_setup.py  # Per-checkout session setup: timezone + system_tenant_scope
├── _tenant_binding.py # RLS tenant binding (app.tenant_id) per pooled connection
├── documents.py       # Document feedback aggregation helpers
├── feedback.py        # Feedback persistence and analytics functions
├── migrate.py         # `python -m baselith.core.db.migrate`: what `baselith db migrate` runs
├── migration_config.py # Locates the packaged migrations; builds the Alembic Config
├── migrations/        # Alembic environment: env.py, script.py.mako, versions/
├── rls_posture.py     # Does row-level security actually apply to this role?
├── rls_verification.py # A posture check that could not run: the debt, and paying it
├── rls_policy.py      # Core's tenant_isolation policy for plugin-owned tables
├── schema.py          # Schema bootstrap via Alembic migrations
├── serializers.py     # Source/row (de)serialization helpers
└── ...
```

`session_setup.py` holds what used to live directly in `connection.py` — the
timezone-apply helpers and, now, `system_tenant_scope()` — split out purely to
keep `connection.py` under the file-size cap. `connection.py` re-exports every
name (`APP_TIMEZONE_NAME`, `SYSTEM_TENANT_ID`, `system_tenant_scope`, plus the
private `_sync_apply_timezone`/`_async_apply_timezone`), so existing imports
and test monkeypatches against `baselith.core.db.connection.<name>` are unaffected. The
RLS tenant-binding helpers (`_current_tenant_for_session`,
`_sync_apply_tenant`, `_async_apply_tenant`) moved to `_tenant_binding.py` for
the same reason and are re-exported from `connection.py` the same way;
`baselith.core.db.connection.DB_RLS_ENABLED` is still the one switch they read, at call
time.

---

## Connection Pool

Connections and cursors are obtained through context-manager helpers. There
is no public `get_pool()` — the pools (`_get_pool` / `_get_async_pool`) are
internal and opened lazily on first use. Threads that ask for the sync pool at
the same moment, as background workers do at boot, share the one that gets built.

```python
from baselith.core.db.connection import (
    get_connection,       # sync connection (context manager)
    get_cursor,           # sync cursor (context manager)
    get_async_connection, # async connection (async context manager)
    get_async_cursor,     # async cursor (async context manager)
    close_pool,           # close the sync pool
    close_async_pool,     # close the async pool
)

# Async usage
async with get_async_cursor() as cur:
    await cur.execute("SELECT 1")
    row = await cur.fetchone()

# Sync usage
with get_cursor() as cur:
    cur.execute("SELECT 1")
    row = cur.fetchone()

# Clean shutdown (e.g. in a worker teardown hook)
close_pool()
await close_async_pool()
```

The async pool must be closed on the event loop that opened it, before that loop ends;
otherwise the process can hang on exit. The API does it at shutdown and the task queue's jobs
do it through [`run_in_job_loop`](task-queue.md#running-async-code-in-a-job). A script of
yours that calls `asyncio.run` awaits `close_async_pool()` as its last step.

Both `get_cursor` and `get_async_cursor` accept an optional keyword-only
`row_factory` (e.g. `psycopg.rows.dict_row`).

### Pool observability

`get_pool_stats()` returns a read-only snapshot of psycopg_pool's own counters
(`pool_size`, `pool_available`, `requests_waiting`, …) for every pool that has
actually been **created** — it never builds or opens a pool, so calling it from
a health endpoint can't trigger a connection. Keys are the pool roles:
`primary`, `primary_async`, `replica`, `replica_async`. Stats are best-effort
telemetry: a pool whose counters cannot be read is skipped and logged at
`debug` as `pool_stats_unavailable` with its role, never raised.

The same numbers are exported to Prometheus, read **when `/metrics` is
scraped** and not before — no timer, nothing kept between scrapes, and a scrape
never imports the database layer or opens a pool. Each series carries one label,
`pool` (the role above), and only pools that were built appear:

| Series | Meaning |
| --- | --- |
| `baselith_db_pool_size{pool}` | Connections the pool holds, idle or lent out |
| `baselith_db_pool_in_use{pool}` | Connections not idle: lent out, or being opened |
| `baselith_db_pool_waiting{pool}` | Requests queued for a connection right now |
| `baselith_db_pool_max_size{pool}` | The ceiling (`DB_POOL_MAX_SIZE`) |

`in_use / max_size` close to 1 with `waiting` above 0 is saturation; the queue
ends in `TooManyRequests` at `DB_POOL_MAX_WAITING` (next section). Under
`PROMETHEUS_MULTIPROC_DIR` (several workers) these series are not served — see
[Observability](observability-module.md#runtime-state-gauges).

### SQL spans (`TELEMETRY_DB_SPANS_ENABLED`)

Off by default. With `TELEMETRY_ENABLED=true` and this flag on, every statement
the pools' cursors execute becomes a `CLIENT` span under the span that is open
(`baselith/core/db/_spans.py`), so a slow request shows which query it waited
for. A span is opened only when the current one is recorded: a request the
sampler dropped, a background poll and a process without the OTel SDK add none.

| Attribute | Example |
| --- | --- |
| span name, `db.query.summary` | `SELECT documents` |
| `db.system.name` | `postgresql` |
| `db.operation.name` | `SELECT` |
| `db.collection.name` | `documents` (absent when the statement names no table plainly, such as a `WITH`, or names one that is not a plain identifier) |
| `error.type`, `db.response.status_code` | `UniqueViolation`, `23505` (failures only) |

The statement text, its parameters and PostgreSQL's error message are never
exported: a plugin may inline a value, and an error message quotes the row that
failed. A table name is exported only as `table` or `schema.table`, each part up
to 63 letters, digits, underscores and spaces: a quoted name can hold any text,
a caller's included, so one of any other shape is left out and the span is named
by its operation alone. The spans around the statement (the agent step, the tool
call, the request) follow the same rule for the error, see
[Observability › Database errors on a span](observability-module.md#database-errors-on-a-span).
The contributed `opentelemetry-instrumentation-psycopg` follows its own
rules on statement text, so it is not installed while this flag is on. `COPY`
and server-side cursors are not covered.

### Saturation and the liveness probe

`DB_POOL_MAX_WAITING` bounds the queue of requests waiting for a pooled
connection. Unset it is `4 x DB_POOL_MAX_SIZE` (80 with the default pool of 20): an
ordinary burst never reaches it, and once the queue is that deep the next request
is refused **at once** with `psycopg_pool.TooManyRequests` (an
`OperationalError`, so the API answers `503` with `Retry-After`) instead of
waiting out `DB_POOL_TIMEOUT` (30 s) to fail anyway. `0` removes the bound, as
before this setting existed. The same bound applies to every pool, the replica's
included.

With `DB_POOL_CHECK` on (the default), the pool probes a connection with a
round trip every time it hands one out, so a failover is found by the pool and not
by the first query of each connection. `DB_POOL_CHECK_SKIP_SECONDS` (default `1`;
`0` probes every checkout) trusts a connection that **answered the probe less than that
many seconds ago** (`baselith.core.db._pool_check.RecentUseCheck`), so each connection is
probed at most once per window however busy it is. After a failover, the first query
on a connection probed inside the window fails instead of the probe; the damage is
bounded by the window and by the pool size. Without it every checkout costs two round trips
instead of one, on a busy service almost always for a connection used milliseconds
ago. Keep it at one or two seconds. A connection the pool has never lent out is always
probed.

Do not give these pools a `reset` hook. psycopg then returns every connection through a
worker task of the event loop that opened the pool; a process that calls `asyncio.run`
more than once, as a background job does, loses those connections when the first loop
ends, and later checkouts wait until `DB_POOL_TIMEOUT`.

### Bounded deletes (`delete_in_batches`)

A sweep that deletes "everything older than the horizon" in one statement holds a
long transaction on a live table and dies against `DB_STATEMENT_TIMEOUT_MS`
(30 s) exactly when it has the most to do. `baselith.core.db.batched_delete.delete_in_batches`
runs a `DELETE` as a loop of bounded statements, one checkout (so one commit)
each, until a batch removes fewer rows than asked. It is what the privacy
retention sweep (`interactions`, `feedback`, `chat_feedback`), the tenant purge
(every tenant table), webhook-delivery and online-evaluation retention and the
tool-ledger purge use. The batch size is `RETENTION_DELETE_BATCH_ROWS` (default
5,000). Statements pick their rows by primary key off the timestamp index (the
tenant purge, which does not know a table's key, by physical address with the
`tenant_id` test repeated), so the same rows match until none remain. A caller
that must report exactly what was erased takes its counts from the `progress`
callback, which fires as each batch commits, so a failure part-way still counts
what was deleted.

### Row-Level Security session binding

Opt-in via `DB_RLS_ENABLED` (default `false`, byte-identical connection path
when off). When enabled, every pool checkout — primary and read-replica, sync
and async — binds `app.tenant_id` to the current request's tenant with
`SELECT set_config('app.tenant_id', …, false)`, memoized on the connection so
an unchanged tenant costs no extra round-trip on repeat checkouts from the
same physical connection. This is the session half of row-level security; see
[Multi-Tenancy › Row-Level Security](../advanced/multi-tenancy.md#defense-in-depth-row-level-security)
for the policies and the role setup that make it actually isolate rows.

Outside a request (a background task, a script) the tenant contextvar may be
unbound, and what that means now depends on the flag:

| `DB_RLS_ENABLED` | Unbound caller |
| --- | --- |
| `false` (default) | Binds `"default"`, exactly as before |
| `true` | Raises `baselith.core.context.TenantContextError` — no tenant is bound, so `app.tenant_id` cannot be set |

The check asks `baselith.core.context.tenant_is_bound()`, not what
`get_current_tenant_id()` resolves to, so it fails closed regardless of
`strict_tenant_isolation`. Work that legitimately runs outside a request wraps
itself in `system_tenant_scope()` instead of being guessed at:

```python
from baselith.core.db.connection import system_tenant_scope

with system_tenant_scope():
    await run_maintenance()
```

`system_tenant_scope()` binds the tenant context to `SYSTEM_TENANT_ID`
(`"system"`) for the whole block and restores the previous value on exit, even
if the body raises — a plain `contextmanager`, so it works in both sync and
async code. Because it binds the tenant *context* (not just the DB session),
everything else that scopes by tenant sees the same explicit identity too.

### RLS and connection poolers

`DB_RLS_TENANT_SCOPE` chooses how the tenant is bound on a checkout:

| `DB_RLS_TENANT_SCOPE` | Binding | Use it with |
| --- | --- | --- |
| `session` (default) | `set_config('app.tenant_id', …, false)`, memoized per pooled connection: a round-trip only when the tenant changes | direct connections, or a pooler in **session** mode |
| `transaction` | every checkout runs inside one `connection.transaction()` and binds with `set_config(…, true)`; the GUC ends with the transaction | a **transaction-mode** pooler (PgBouncer `pool_mode = transaction`) |

The session binding is unsafe behind a transaction-mode pooler: consecutive
statements of one checkout can land on different backends, one of them still
carrying another tenant's `app.tenant_id`, and the policies then isolate
nothing. A transaction is the unit such a pooler pins to one backend, so a
transaction-local GUC cannot leak.

In the `session` scope a binding that is interrupted half-way (a cancelled task,
a timeout) may have reached the server without the caller seeing it return. The
memo is dropped before the statement and written only after it, so such a
connection is bound again at its next checkout, whichever tenant takes it.

The transaction scope has two costs to know before turning it on:

- **One checkout is one transaction.** The work commits when the `with` block
  exits cleanly and rolls back when it raises, and a failed statement aborts
  the rest of that checkout (`InFailedSqlTransaction`). A caller's own
  `connection.transaction()` becomes a savepoint, so code that already scoped
  its writes keeps working.
- **A long-held checkout is an open transaction.** It counts against
  `DB_IDLE_IN_TRANSACTION_TIMEOUT_MS` (default 60 s) and holds the backend for
  its whole duration, so do not keep a connection checked out across a slow
  LLM call or a stream.

`DB_PREPARED_STATEMENTS=false` is the setting this configuration already uses
to say "transaction pooler", so `DB_RLS_ENABLED=true` together with it **and**
the `session` scope is refused:

- at startup, by `enforce_rls_posture` (`RlsBypassError`), in **every**
  environment and before a connection is opened;
- when a pool is first built (`RuntimeError: Refusing to open the database
  pool: …`) — the backstop for entry points that never run the startup checks:
  the CLI, the task-queue worker, a migration Job.

The refusal is described by `StorageConfig.rls_pooler_conflict()`, which returns
the reason or `None`. `DB_RLS_TENANT_SCOPE=transaction` resolves it;
`BASELITH_ALLOW_RLS_BYPASS` does not cover this conflict.

### Who creates the schema

`baselith.core.db.ddl` holds the schema-ownership policy: **Alembic owns every table**.
A store that self-initializes its schema on the shared pool forces the runtime
role to hold DDL privileges in production and leaves the table with no migration
history. `skip_runtime_ddl()` gates the four stores that used to do it
(`baselith.core.a2a.task_store_postgres`, `baselith.core.orchestration.checkpoint_postgres`,
`baselith.core.prompts.store_postgres`, `baselith.core.storage.postgres`):

| `DB_RUNTIME_DDL` | Behaviour |
|---|---|
| unset (default) | allowed outside production, refused when `APP_ENV=production` |
| `true` | always allowed — single-role local Postgres |
| `false` | never allowed — the migrations Job owns the schema |

When refused, the store logs `runtime_ddl_skipped` at `debug` and continues; the
table is expected to exist already. A genuinely missing table then surfaces as an
ordinary query error naming it, instead of an opaque permission error on a
`CREATE`.

`RLS_PROTECTED_TABLES` lists the tenant-scoped tables carrying a
`tenant_isolation` row-level-security policy — including `webhook_endpoints`
and `webhook_deliveries`, which migration `011_webhooks` creates with the
system-tenant escape already in the predicate, `online_eval_results`
(online evaluation verdicts, migration `013_online_eval_results`) and
`mcp_tasks` (durable MCP task handles, migration `015_mcp_tasks`) and
`webhook_outbox` (the webhook transactional outbox, migration
`016_webhook_outbox`), born the same way, as are `user_memories` and
`user_memory_settings` ([User Memories](user-memories.md), migration `020_user_memories`). `agent_checkpoint_history` joins them
through migration `017_checkpoint_history_tenant`: it keeps a full copy of the run
state per version and had **no `tenant_id` column**, so no policy could cover it
and the tenant purge never found it. The migration adds the column (existing
snapshots take their tenant from the parent checkpoint, then from the snapshot's
own document, else `default`), an index on `(tenant_id, run_id)` and the same
policy; `PostgresCheckpointStore` writes the tenant on every snapshot from then
on. The migration does **not** hold the table's `ACCESS EXCLUSIVE` lock across its
backfill: see [Migrations that must not lock a table](#migrations-that-must-not-lock-a-table).
See
[Multi-Tenancy](../advanced/multi-tenancy.md#defense-in-depth-row-level-security)
for the two-role deployment that makes those policies effective.

### Plugin-owned tables

A plugin table with a `tenant_id` column is built by the plugin's
`init_schema()`, not by the migrations, so it gets its policy from
`baselith.core.db.rls_policy.tenant_isolation_ddl(tables)`: the same `tenant_isolation`
predicate as migration 010, owner-guarded and idempotent. `row_tenant_scope(key)`
binds the key a plugin writes rows under when that is not the session tenant.
It only binds a key the bound identity derives to — the tenant, or the user id
under personal tenancy; any other key raises `ForeignTenantKeyError` (a
`ValueError`, exported from `baselith.core.db.rls_policy`), so a plugin cannot reach
another tenant's rows by passing its id.
See [Plugin tables](../advanced/multi-tenancy.md#plugin-table-policies).

### Is row-level security actually enforced?

Enabling `DB_RLS_ENABLED` and running the migrations puts three things in place
— the pool binds `app.tenant_id`, the tables carry a policy, the policy reads
the GUC — and **none of them means isolation is enforced**. PostgreSQL skips a
policy entirely for:

- a **`SUPERUSER`** role — policies never apply to one;
- a role carrying **`BYPASSRLS`**;
- the **table owner**, unless the table also has `FORCE ROW LEVEL SECURITY`,
  which migration 008 deliberately does not set so that migrations and
  un-tenanted maintenance keep working.

The default `DB_USER` is the role that owns everything Alembic creates, so a
deployment can have RLS switched on in three places and no isolation at all,
with nothing in the logs saying so.

`baselith/core/db/rls_posture.py` closes that gap. At startup, when `DB_RLS_ENABLED` is
on, it reads the three vectors back from the catalogs and reports what it finds:

```python
from baselith.core.db.rls_posture import describe_rls_bypass, probe_rls_posture

posture = await probe_rls_posture(conn)
problem = describe_rls_bypass(posture)   # None when isolation really applies
```

In **production** a bypass **refuses the boot** — a deployment that believes the
database is isolating tenants and is wrong has no other moment to find out.
Outside production, or with `BASELITH_ALLOW_RLS_BYPASS=true` (an auditable
escape hatch, like `BASELITH_ALLOW_UNVALIDATED_HOST`), it logs at ERROR instead.
The flag is read by the shared boolean parser, so `on`, `yes` and `1` also
work, and an unrecognised value keeps it off with a warning
([Configuration › Boolean environment flags](config.md#boolean-environment-flags)).
With `DB_RLS_ENABLED` off the check is a no-op: nothing was claimed, so there is
nothing to contradict.

The remedy it points at is a least-privilege role, provisioned for you by
`database.runtimeRole` in the Helm chart or by
`deploy/postgres/initdb/10-runtime-role.sh` under `compose.rls.yaml`:

```sql
CREATE ROLE baselith_runtime LOGIN PASSWORD '…'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
```

Migrations keep running as the owner; only the serving processes drop to it.

#### What else the posture reports

The refusal above concerns the tables this repository creates. The same probe
also reads every **other** table in the search path that carries a `tenant_id`
column (a plugin store, a table a deployment added) and the pgvector collection
tables, and `describe_rls_coverage_gaps(posture)` says what the policies do not
cover:

| Finding | Meaning |
|---|---|
| `uncovered_tables` | a `tenant_id` table with RLS off, or on with no policy |
| `owned_extra_tables` | a table with a policy that this role owns without `FORCE` |
| `payload_tenant_tables` | pgvector `vs_<collection>` tables |

This is **advice, never a refusal**: it is logged at `ERROR` in production and at
`WARNING` elsewhere, and does not change when the boot is refused (only the
bypass reasons above do). The pgvector tables are a documented limit, not a
fault the check can clear: they hold the tenant only inside the JSONB payload,
which a row-level policy cannot read, so isolation there is the application's
tenant filter alone. Migrating them to a tenant column is a separate decision.
`FORCE ROW LEVEL SECURITY` is still never set by the framework (it would change
what owner-run migrations and un-tenanted maintenance see); a role that owns its
tables is reported, and the fix is the least-privilege role above.

#### When the check cannot run

An unreachable database used to cost one warning and let a production pod serve
with its isolation never asked about. With `DB_RLS_ENABLED=true` in production a
check that could not run now leaves the process **unverified**
(`baselith.core.db.rls_verification.rls_unverified()`):

- the first pool checkout that succeeds re-probes on that connection
  (`reverify_on_checkout`, a bool read otherwise) and clears the state only when
  the posture is sound, or when `BASELITH_ALLOW_RLS_BYPASS=true` accepts it;
- a failing re-probe backs off five seconds before trying again; a bypassing role
  found at that moment is logged at `ERROR` with the boot-refusal sentence and
  keeps the pod unverified. A checkout is never failed by any of this;
- `GET /health/ready` answers `503` while `rls_unverified()` is true, so the pod
  stays out of the Service endpoints until a probe finds the posture sound.

With `DB_RLS_ENABLED` off, or outside production, nothing is recorded and nothing
changes. The re-probe covers the async pool (the one readiness uses).

### Who runs the migrations

`init_db()` runs the Alembic upgrade at boot unless
`DB_MIGRATIONS_ON_STARTUP=false` (the pre-deploy migration-job mode the Helm
chart uses). The upgrade itself runs inside `system_tenant_scope()`: schema
work happens at boot, outside any request, so there is no tenant to inherit —
with `DB_RLS_ENABLED=true` the [session binding](#row-level-security-session-binding)
above refuses to invent one, so migrations have to name themselves as system
work.

The app's startup path initializes Postgres eagerly only when a **plugin**
declares it a required resource. Core's own tables — `chat_feedback`,
`interactions`, `feedback`, `tenants` — are not a plugin's concern, so
`should_run_core_schema_init()` covers the gap: when Postgres is enabled and no
plugin requires it, the lifespan still runs the upgrade through
`init_core_schema_best_effort()`.

That path is deliberately non-fatal. "Postgres enabled but no plugin needs it,
and the database is down" was a degraded boot before; making the fallback fatal
would turn it into a crash loop. The failure is logged at `error` as
`core_schema_init_failed`, which is what an operator needs when the first write
starts returning 500s.

### Migrations that must not lock a table

A migration runs in one transaction, and a transaction keeps every lock it takes
until it commits: `ALTER TABLE ... ADD COLUMN` takes `ACCESS EXCLUSIVE` for an
instant, but followed by a backfill and an index build in the same transaction it
blocked every read and write of the table for the whole of them (measured on
400,000 history rows: the lock was held 1.5 s of a 2 s migration; on a large table
that is minutes of outage). A revision avoids it in three steps, written into the
revision itself (017 and 018) rather than imported, because a revision is history
and loads with Alembic and SQLAlchemy alone:

- `op.get_context().autocommit_block()` runs statements outside any transaction.
  Alembic commits what precedes the block (releasing the locks), runs the block on
  an `AUTOCOMMIT` connection and opens a fresh transaction after it.
  `migrations/env.py` ends the transaction its two `SET` statements auto-begin, so
  Alembic owns the transaction and can do this; the chain still runs in one
  transaction otherwise.
- A backfill splits its `UPDATE` over contiguous key ranges (2,000 rows each, one
  commit each); statements write only rows whose value would change, so a re-run
  writes nothing.
- An index is `CREATE INDEX CONCURRENTLY IF NOT EXISTS`, which lets writers carry
  on. A build that failed (a lock timeout, a deadlock) leaves an `INVALID` index,
  which `IF NOT EXISTS` would keep; the revision drops such a leftover first, so a
  re-run rebuilds it.

A unit test pins that no revision imports the package.

Everything before an `autocommit_block()` is committed unconditionally, so a
migration that uses it must be idempotent end to end (they all are): a boot that
dies between the commit and the end finds the revision still unstamped and runs it
again, touching only what is left. `BASELITH_MIGRATION_LOCK_TIMEOUT` (5 s) still
bounds how long any statement waits for a lock, a `CONCURRENTLY` build's wait for
older transactions included; if a long transaction makes it fail, the next run
drops the invalid index and tries again.

Migration `017_checkpoint_history_tenant` is written this way. `018_live_run_partial_indexes`
builds two partial indexes, `ix_agent_checkpoints_live ON agent_checkpoints
(tenant_id) WHERE status IN ('running', 'awaiting_approval')` and
`ix_a2a_tasks_live ON a2a_tasks (tenant_id) WHERE status IN ('submitted',
'working')`, for the two queries that wake every few minutes and look for a few
dozen live rows among millions of finished ones (crash recovery's
`list_resumable`, the A2A orphan sweep). They do not contain `updated_at`: every
step rewrites it, and an index on it would make each of those updates non-HOT.
Measured on 300,000 finished runs and 250 live ones, the cross-tenant
`list_resumable` went from a sequential scan (9.2 ms, 2,852 buffers) to a read of
the partial index (0.08 ms, 5 buffers); the a2a orphan select from 9.1 ms to
0.04 ms. A partial index serves a query only when the planner can *prove* the
query's `WHERE` implies the index predicate, which it cannot for a bound array
(`status = ANY($1)`) once psycopg's prepared statement switches to a generic plan:
`list_resumable` therefore spells `status IN ('running', 'awaiting_approval')` in
the statement text, and a test pins that text against both `RESUMABLE_STATUSES`
and the migration. `019_checkpoint_data_lz4` sets `COMPRESSION lz4` on the two
checkpoint `data` columns where the server supports it (PostgreSQL 14 or later,
built with lz4; probed through `pg_settings`, so it is a no-op that cannot fail on
anything older): values written from then on are compressed and decompressed
faster, and existing rows are not rewritten.

### Schema revision check at startup (`DB_SCHEMA_CHECK`)

After the health probes, `baselith.core.api._schema_check.check_schema_revision()`
compares the database's Alembic revision with the packaged head:

| `DB_SCHEMA_CHECK` | Behind the head |
| ----------------- | --------------- |
| `strict` | startup aborts with `SchemaRevisionMismatchError`, naming the current and head revisions and the fix (`baselith db migrate`) |
| `warn` | logged at `error`, startup continues |
| `off` | not compared |
| unset | `strict` when `APP_ENV=production`, `off` elsewhere |

A replica that serves code expecting a column the database lacks fails on the
first request that touches it, long after the rollout reported healthy, so
production refuses to start. Deployments that roll out first and migrate out
of band afterwards set `DB_SCHEMA_CHECK=warn` explicitly.

A database **ahead** of the packaged head — stamped with a later revision,
because a newer image already migrated it — only warns, in every mode. That is a
rollback or an old pod restarting mid rolling deploy, not a stale schema, and
refusing to start would make the rollback impossible. An unknown revision that is
*not* a later one counts as a mismatch, as in the table above. See
[how the two are told apart](#a-database-from-a-later-release).

A check that cannot *run* — PostgreSQL unreachable, the revision unreadable —
only warns, in every mode: an unreachable database is an outage the app rides
out degraded, and refusing to boot on it would turn a database blip into a
fleet-wide crash loop that the readiness probe already reports more precisely.

### PostgreSQL down at boot: one probe, not a timeout per step

Every boot step that touches the database used to discover an outage on its
own, through a pool checkout that waits the full `DB_POOL_TIMEOUT` (30 s by
default). With PostgreSQL down the checkpoint-store DDL and the health probe
waited in series, and boot took ~40 s (~70 s with a plugin that created its
schema in `initialize`) before the app came up degraded.

`baselith.core.db.reachability.probe_postgres()` opens **one direct connection** (no
pool, so no retry loop) bounded by a short connect timeout (`PROBE_TIMEOUT_S`,
5 s), runs `SELECT 1` and records the outcome. The lifespan runs it once,
before any schema work, and the later steps reuse it:

| Step | Probe saw the database down |
| --- | --- |
| `init_core_schema_best_effort()` | skips Alembic, logs `core_schema_init_skipped` at `error` |
| checkpoint store | deferred to a background retry (see [Orchestration](orchestration.md)) |
| startup health check | one cheap re-probe, no pool warm-up or checkout |

Boot with the database down now takes well under a second, and
`/health/ready` answers 503 until it returns. With the database up nothing
changes except one extra short-lived connection at boot. The outcome is a
hint only: `last_postgres_probe()` is `None` in entry points that never probe
(CLI, workers), and those behave exactly as before.

!!! warning "Before this existed"
    A deployment whose enabled plugins listed Postgres as merely *optional*
    booted healthy with no schema at all, and the first `POST /v1/feedback`
    returned 500 with `relation "chat_feedback" does not exist`.

```python
from baselith.core.db import get_pool_stats

for role, counters in get_pool_stats().items():
    print(role, counters.get("pool_available"), counters.get("requests_waiting"))
```

### Read replicas (opt-in)

Set `DB_REPLICA_URL` to route **read-only** queries to a Postgres read replica
and offload the primary. Use the dedicated read API:

```python
from baselith.core.db import get_read_connection, get_async_read_connection

async with get_async_read_connection() as conn:
    await conn.execute("SELECT ...")   # served by the replica when configured
```

Behaviour is **additive and safe**:

- When `DB_REPLICA_URL` is unset, the read API transparently falls back to the
  primary pool — existing call sites are unchanged.
- The replica pool is created lazily only when configured.
- Use it only for queries that tolerate replication lag; never for writes or
  read-after-write within the same logical operation (those must use the primary
  `get_connection` / `get_async_connection`).

`get_async_cursor(read_only=True)` is the cursor-level form. It is what these
reads use, and nothing else does: the operator **run listing**
(`PostgresCheckpointStore.list_runs`), **feedback analytics**, the **webhook delivery
listing**, the **online-evaluation listing** and the **subject-access export** of
`interactions`/`feedback`. Approval listings and decisions, claims, recovery sweeps,
erasure's lookups and every write stay on the primary (a test pins the list of
modules that may read from the replica, and that the ones that must not, do not).
Unset `DB_REPLICA_URL`, `read_only=True` is the primary pool and changes nothing.

`close_pool()` / `close_async_pool()` also close the replica pools.

---

## Feedback Persistence

`baselith/core/db/feedback.py` exposes async module functions. Tenant scoping is
applied automatically from the current tenant context.

```python
from baselith.core.db.feedback import (
    insert_feedback,
    get_feedbacks,
    get_feedback_analytics,
)

# Insert a feedback row (feedback is "positive" or "negative")
await insert_feedback(
    query="What is RAG?",
    answer="RAG stands for...",
    feedback="positive",
    conversation_id="conv-123",
    sources=[{"doc_id": "doc-1", "score": 0.95}],
    comment="Very helpful!",
)

# `sources` may be any iterable, a generator included: it is materialized
# once, serialized into the row, and its `document_id`s bump the graph's
# per-document feedback counters.
#
# Each distinct `document_id` is one blocking graph call, run with a timeout
# (`graph_feedback_timeout`, default 5 s) and at most
# `GRAPH_FEEDBACK_CONCURRENCY` (8) in flight at once, so a row citing many
# documents queues behind that bound instead of occupying that many threads of
# the shared pool. A failed call is logged and never fails the insert. The API
# caps `sources` at 50 references before it gets here
# (`POST /feedback`, see the REST API page).

# List feedback, optionally filtered and limited
positives = await get_feedbacks("positive", limit=50)

# Rich analytics: counts, daily time series, recent + top queries, cited sources
analytics = await get_feedback_analytics(days=30, recent_limit=20, top_limit=10)
```

!!! note "Bounded scans"
    `get_feedback_analytics()` always applies a time window — when `days` is
    `None` it falls back to `feedback_analytics_default_days` (default 90) — and
    the per-document source aggregation is capped at
    `feedback_analytics_doc_scan_limit` rows (default 10 000). This keeps the
    cited-sources rollup from degrading into an unbounded full-table scan as the
    feedback table grows.

---

## Document Feedback Aggregation

`baselith/core/db/documents.py` provides helpers that aggregate feedback per cited
document — not a document CRUD repository.

```python
from baselith.core.db.documents import (
    fetch_document_feedback_rows,
    get_document_feedback_summary,
    build_document_stats,
)

# Aggregated stats per document cited across feedback entries
summary = await get_document_feedback_summary(min_total=0)

# The retried read behind it, if you want the raw rows
rows = await fetch_document_feedback_rows(tenant_id, since)

# Pure helper: build stats from raw rows (returns (stats, aliases))
stats, aliases = build_document_stats(rows)
```

Keys in `summary` are the canonical document key (`id::…`) plus every alias
(`path::…`, `url::…`) pointing at the same aggregate, so a retrieval hit can be
looked up by whichever identifier it carries.

### Where the rows come from

The rollup reads **`chat_feedback`**, not `feedback`. The two tables are not
interchangeable: `feedback` scores interactions and carries no citations, while
the `feedback` / `sources` / `timestamp` columns this aggregation needs live on
`chat_feedback` — the same source `baselith.core.db.feedback.get_feedback_analytics`
uses for its document rollup.

!!! warning "Read-only result"
    `get_document_feedback_summary()` hands back the **cached** mapping, shared
    by every concurrent caller. Never mutate it (or the per-document dicts
    inside it) — copy first if you need to annotate the aggregate. Aliases point
    at the *same* dict object as their canonical key, so a write through one key
    is visible through all of them and through every other request served from
    that cache entry.

### Caching on the RAG hot path

`RetrievalScoringMixin.apply_feedback` (`baselith/core/chat/mixins/retrieval_scoring.py`,
mixed into `RetrievalPipeline`) calls this rollup each time the feedback step
runs — `score_documents` schedules it (`next_action = "apply_feedback"`) while
`FEEDBACK_BOOST_ENABLED` is `true` (the default) — and each call scans up to
`FEEDBACK_ANALYTICS_DOC_SCAN_LIMIT`
rows and aggregates them in Python. Recomputing that per request is pure
overhead, so the result is memoised:

- **Per `(tenant_id, min_total)` TTL cache** — a `TTLCache` (maxsize 256,
  metrics name `document_feedback_summary`) holding the aggregate for
  `FEEDBACK_SUMMARY_CACHE_TTL` seconds (**default `60.0`**; `0` disables the
  cache and recomputes on every call).
- **Single-flight** — concurrent misses for the same key are coalesced, so a
  cold cache under load triggers one scan rather than one per in-flight
  request. The winner re-checks the cache after acquiring the slot.
- **Aggregation off the event loop** — the roll-up itself is pure CPU
  (about 90 ms for a scan at the 10 000-row cap). Above 500 rows it runs in a
  worker thread, so a cache refresh does not stall the other requests on the
  worker; smaller scans stay inline, where a thread hop would cost more.

### Retry policy

`fetch_document_feedback_rows()` is wrapped in `@retry(max_attempts=3,
base_delay=0.5, exponential_base=2.0)` restricted to
`RETRYABLE_DB_ERRORS = (psycopg.OperationalError, psycopg.InterfaceError)`.

!!! info "Retry only what can succeed on a second try"
    Transient connection faults are worth re-running; a schema or SQL error is
    deterministic. Retrying the latter only multiplies latency and pool
    checkouts before failing the request anyway — three attempts with
    exponential backoff on a query that can never succeed is a self-inflicted
    stall on the request path. Scope retry predicates to the faults that are
    actually transient.

---

## Schema Management

Schema is managed through Alembic migrations. `ensure_schema()` runs
`alembic upgrade head` against the [packaged migrations](#where-the-migrations-come-from); `init_db()` wraps it and is a no-op when PostgreSQL
is disabled. `init_db()` additionally runs that call inside
[`system_tenant_scope()`](#who-runs-the-migrations) — `ensure_schema()` called
directly does not, so a caller invoking it outside `init_db()` under
`DB_RLS_ENABLED=true` must bind its own tenant context first.

```python
from baselith.core.db.schema import init_db, ensure_schema

# Idempotent: applies pending Alembic migrations (skips if POSTGRES_ENABLED is false)
await init_db()

# Or run migrations directly
await ensure_schema()
```

Migrations under `baselith/core/db/migrations/versions/` create the core tables, including
`tenants`, `chat_feedback`, and `interactions`.

### Where the migrations come from

The Alembic environment ships **inside the package**, so a `pip install
baselith-core` deployment can migrate from any working directory — no
checkout, no `alembic.ini` beside the process. Every code path that runs or
inspects migrations resolves them through `baselith.core.db.migration_config`:

| Name | What it does |
| --- | --- |
| `migrations_dir()` | The installed `baselith/core/db/migrations` directory; raises `MigrationsNotFoundError` when `env.py` or `versions/` is missing |
| `build_alembic_config()` | An Alembic `Config` whose `script_location` is that directory. It reads no `alembic.ini`, so it does not depend on the cwd |
| `is_newer_revision(revision, head)` | Whether a revision this package does not ship comes from a later release |
| `migration_heads()` | The head revision(s), after loading every revision module — the cheapest proof the scripts are importable |

`schema.upgrade_head()` applies them under the migration advisory lock;
`ensure_schema()` runs it in an executor, and `python -m baselith.core.db.migrate`
(what `baselith db migrate` spawns) runs it in a child process. The production
startup check compares the database revision against the same packaged head,
and `baselith doctor` **fails** its `DB Migrations` check when the scripts
cannot be located or loaded.

#### Processes that migrate together

Any number of processes may call `upgrade_head()` at once: workers, replicas,
`baselith db migrate` while the API boots. One gets the lock and migrates, the
others ask for it again every half second and then find nothing to do. They poll
with `pg_try_advisory_lock` because a session blocked inside `pg_advisory_lock`
keeps a snapshot open, and `CREATE INDEX CONCURRENTLY` in the leader would wait
for it until `lock_timeout` failed the migration. After 30 minutes a waiter raises
`TimeoutError` instead of migrating next to a leader that is still at work. Releases up to 1.10.0 still
wait the old way, so during a rolling upgrade do not let their pods migrate at
boot (`DB_MIGRATIONS_ON_STARTUP=false`, which the Helm chart sets).

#### A database from a later release

When the code is rolled back and the schema is not, Alembic finds a revision it
cannot look up. `upgrade_head()` then decides from the number the revision id
starts with:

| Database revision | Result |
| --- | --- |
| A single one, numbered after the packaged head (`024_…` against `023_…`) | Nothing is applied, `database_schema_newer_than_package` is logged at `warning`, startup continues |
| Anything else this package does not ship: no number, a number not after the head, several rows | `database_schema_revision_unknown` is logged at `error` and Alembic's `CommandError` is raised |

The number is the only evidence there is, so every new revision id must start with
the next number (a test checks the packaged chain), and an invented id with a high
number is taken for a later release. The
[rollback runbook](../advanced/runbooks.md#rolling-back-a-release) has the
procedure, including for releases up to 1.10.0, which fail in both cases.

The repository-root `alembic.ini` remains for developers, who run the `alembic`
CLI directly (it takes no lock): its
`script_location = %(here)s/baselith/core/db/migrations` points at the same directory,
relative to the ini itself. New revisions still come from `alembic revision`
at the repository root.

---

## Configuration

```bash
POSTGRES_ENABLED=true
DB_HOST=localhost
DB_PORT=5432
DB_NAME=baselith
DB_USER=baselith
DB_PASSWORD=your-strong-password   # SecretStr — required when APP_ENV=production
DB_POOL_MIN_SIZE=1                 # Minimum connections in pool
DB_POOL_MAX_SIZE=20                # Maximum connections in pool
DB_POOL_TIMEOUT=30.0               # Seconds to wait for an available connection
DB_STATEMENT_TIMEOUT_MS=30000      # Server-side cap per statement (0 = unbounded)
DB_RLS_ENABLED=false               # Bind app.tenant_id per checkout for row-level security — see below
DB_PREPARED_STATEMENTS=true        # false behind a transaction-mode pooler — see PgBouncer below
DB_RLS_TENANT_SCOPE=session       # 'transaction' behind a transaction-mode pooler — see below
DB_IDLE_IN_TRANSACTION_TIMEOUT_MS=60000  # Kill a session idle inside an open transaction
DB_CONNECT_TIMEOUT=10              # libpq connect deadline in seconds (0 = wait for the OS)
DB_TCP_KEEPALIVES_IDLE=30          # Idle seconds before the first keepalive probe (0 = OS default)
DB_TCP_KEEPALIVES_INTERVAL=10      # Seconds between unanswered probes
DB_TCP_KEEPALIVES_COUNT=3          # Unanswered probes before the connection is dead
DB_TCP_USER_TIMEOUT_MS=60000       # Unacknowledged-data deadline (Linux; 0 = OS default)
DB_SCHEMA_CHECK=                   # strict | warn | off; unset = strict in production — see below
```

Feedback aggregation (read by `baselith/core/db/documents.py` at import time):

| Variable | Default | Effect |
| -------- | ------- | ------ |
| `FEEDBACK_ANALYTICS_DEFAULT_DAYS` | `90` | Lookback window for the rollup scan |
| `FEEDBACK_ANALYTICS_DOC_SCAN_LIMIT` | `10000` | Hard row cap on that scan |
| `FEEDBACK_SUMMARY_CACHE_TTL` | `60.0` | Seconds the document rollup is cached per `(tenant, min_total)`; `0` disables caching |

!!! info "Session budgets"
    Every pool (sync, async, and both read-replica pools) bakes two server-side
    guards into the libpq startup options of each connection, so no
    per-checkout `SET` round-trip is needed:

    - `statement_timeout` (`DB_STATEMENT_TIMEOUT_MS`, default 30 000 ms) —
      any statement running longer is cancelled by the server, preventing
      slow-query attacks and runaway analytics from starving the pool.
    - `idle_in_transaction_session_timeout` (`DB_IDLE_IN_TRANSACTION_TIMEOUT_MS`,
      default 60 000 ms) — a session that opened a transaction and went quiet
      (leaked connection, handler crashed mid-transaction) is terminated
      before the locks it holds block everyone else. The pools run in
      autocommit mode, so only explicit transactions are affected.

    Set either to `0` to hand the decision back to the server defaults.

!!! info "Transport budgets"
    The server-side budgets above do nothing for a database that stops
    answering at the network level. `StorageConfig.conninfo` (and
    `replica_conninfo`) therefore append libpq transport parameters to every
    DSN they hand out — the pools, the startup schema check, Alembic and the
    CLI all read it:

    - `connect_timeout` (`DB_CONNECT_TIMEOUT`, default 10 s) — a connect to a
      blackholed host fails instead of waiting out the OS TCP timeout, which is
      minutes. `PGCONNECT_TIMEOUT` in the environment wins when set.
    - `keepalives=1` with `keepalives_idle` / `keepalives_interval` /
      `keepalives_count` (30 s / 10 s / 3) — a pooled connection whose peer
      vanished (failover, NAT or load-balancer idle expiry) is detected in
      about a minute instead of the OS default of two hours.
    - `tcp_user_timeout` (`DB_TCP_USER_TIMEOUT_MS`, default 60 000 ms, Linux)
      — a write to such a peer gives up instead of retransmitting for up to
      ~15 minutes. Keep it at or above `idle + interval × count`.

    They are merged, never forced: a parameter an explicit `DATABASE_URL` or
    `DB_REPLICA_URL` already names — URL or `key=value` form — keeps its
    value, and the rest of the DSN is preserved byte for byte. `0` leaves a
    knob to libpq and the operating system.

!!! warning "Pool size is per worker"
    Every uvicorn worker is its own process with its own pool, so peak demand
    is `DB_POOL_MAX_SIZE × WEB_CONCURRENCY`, not `DB_POOL_MAX_SIZE`. With the
    default of 20 per pool, four workers already claim 80 of PostgreSQL's
    default 100 `max_connections` before the migrations job, the RQ worker or
    a second replica connect. Once the startup health probe has reached the
    database, `baselith.core.db.pool_budget.check_connection_budget()` reads
    `max_connections` and `superuser_reserved_connections` from the server and
    logs `db_pool_budget_exceeds_max_connections` (with the per-worker size
    that would fit) when the budget overflows. It runs inside
    `system_tenant_scope()` — with `DB_RLS_ENABLED` an unbound checkout is
    refused, and the check used to be silently skipped — and gives up after
    `timeout` seconds (default 5). It is informational: it never blocks
    startup and returns `None` when the settings cannot be read.

### PgBouncer

psycopg promotes a statement to a server-side prepared statement after it has
run five times on a connection. Behind PgBouncer in **transaction** pooling
mode (older than 1.21, or without `max_prepared_statements`) the next execution
can land on a backend that never saw the `PREPARE` and fails with
`prepared statement "_pg3_0" does not exist`. Set `DB_PREPARED_STATEMENTS=false`
to pass `prepare_threshold=None` to every pool. Two more things to know in
that mode:

- the libpq `options` startup parameter that carries `statement_timeout` /
  `idle_in_transaction_session_timeout` is rejected by PgBouncer unless listed
  in `ignore_startup_parameters` — and then silently dropped, so set the
  budgets on the role instead (`ALTER ROLE app SET statement_timeout = '30s'`);
- the timezone and, by default, the RLS `app.tenant_id` binding are
  session-scoped `set_config` calls memoized per client connection, which a
  transaction-mode pooler does not pin to one backend. With
  `DB_RLS_ENABLED=true` set `DB_RLS_TENANT_SCOPE=transaction`: RLS with
  `DB_PREPARED_STATEMENTS=false` and the session scope is refused at boot —
  see [RLS and connection poolers](#rls-and-connection-poolers).

### Indexes behind the hot queries

Checked with `EXPLAIN (ANALYZE, BUFFERS)` against a seeded
`pgvector/pgvector:pg17` (300k rows per table):

| Query | Index |
| ----- | ----- |
| Feedback list / analytics (`tenant_id = ? [AND timestamp >= ?] ORDER BY timestamp DESC LIMIT`) | `idx_chat_feedback_tenant_timestamp` |
| Feedback analytics by question (`tenant_id = ? GROUP BY query`) | none on `query`, on purpose (see below) |
| Document rollup (`… AND sources IS NOT NULL`) | `idx_chat_feedback_tenant_sources` (partial) |
| Interactions by session | `idx_interactions_tenant_session_ts` |
| Webhook deliveries per tenant | `ix_webhook_deliveries_tenant_created` |
| Webhook outbox claim (due `pending` rows, oldest first) | `ix_webhook_outbox_due` (partial, migration 016) |
| Webhook outbox depth gauge and retention of `dead` rows | `ix_webhook_outbox_dead` (partial on `created_at`, migration 022) |
| Webhook retention sweep (`created_at < ?`, all tenants) | `ix_webhook_deliveries_created_at` (migration 012; before it the sweep read the whole composite index) |
| Online-evaluation retention sweep (`created_at < ?`, all tenants) | `ix_online_eval_results_created_at` (migration 013) |
| MCP task-handle prune (`tenant_id = ? AND expires_at <= ?`) | `ix_mcp_tasks_tenant_expires` (migration 015) |
| User memories of a person, latest first / one row per fact | `ux_user_memories_owner_content` (unique, migration 020) |
| User-memory retention sweep (`updated_at < ?`, all tenants) | `ix_user_memories_updated_at` (migration 020) |
| Tool-ledger retention sweep | `ix_tool_invocations_created_at`, via a redundant `created_at` bound (see below) |
| Checkpoint run listing (`tenant_id = ?`) | `idx_agent_checkpoints_resumable` |

`chat_feedback.query` is deliberately **not** indexed either. It holds a question
of up to 8,000 characters and a btree entry cannot exceed 2,704 bytes, so until
migration `021_drop_feedback_query_idx` feedback on a long question passed
validation and then failed to insert. No statement looks a question up by its
text, and the analytics grouping chose the same plan with and without the two
indexes that migration drops. Do not index a column of free text whole: use a
digest or a bounded prefix.

`updated_at` is deliberately **not** indexed on `tool_invocations` or
`agent_checkpoints`: it is rewritten on every tool completion and every
checkpoint step, and an index on it would turn each of those updates non-HOT.
The same goes for the run-lease columns migration 014 adds to
`agent_checkpoints` (`owner`, `lease_expires_at`): the lease heartbeat rewrites
`lease_expires_at` every third of a lease, and recovery reads it only for the
handful of rows `list_resumable` already returned. `resume_attempts`
(`023_checkpoint_resume_attempts`, `INTEGER NOT NULL DEFAULT 0`) has no index for the
same reason. Its default is a constant, so adding it rewrites no row, and the previous
release works on the upgraded table because its statements name their columns. It
counts the [resumptions without progress](orchestration.md#a-run-that-never-advances).
The ledger sweep therefore bounds `created_at` as well — `created_at` is never
later than `updated_at`, so the extra predicate removes nothing and turns a
full-table seq scan (3 354 buffers) into an index range scan (3 buffers). The
checkpoint run listing appends its filters only when given instead of the
`(%s IS NULL OR col = %s)` catch-all, which a prepared statement's generic plan
could only answer with a seq scan, and strips `steps`, `trajectory`,
`plugin_data` and `answer` server-side (a 500-run page went from 427 kB to
94 kB on the wire).

The time tests in the `WHERE` clauses of the user-memory retention sweep and of
the webhook outbox read `now()`, not `clock_timestamp()`. Both are the database
clock, but `clock_timestamp()` is volatile, so a comparison against it cannot
use an index. Measured on Postgres 16: the user-memory retention sweep
over 500,000 rows went from a sequential scan (26,501 buffers, 124 ms) to a
bitmap scan of `ix_user_memories_updated_at` (9,012 buffers, 6 ms), and the
webhook outbox claim with 300,000 pending rows, none of them due, from 23,899
buffers (89.7 ms) to 3 (0.02 ms); see
[Webhooks › Transactional outbox](webhooks.md#transactional-outbox-webhook_outbox_enabled).

To override the limit for specific long-running operations (e.g. migrations), run the following inside that transaction:

```sql
SET LOCAL statement_timeout = 0;
```

!!! warning "Multi-Tenancy"
    Feedback functions resolve and persist `tenant_id` from the current
    tenant context to enforce data isolation. Never bypass this with raw SQL
    that omits the tenant column.
