<!-- markdownlint-disable MD046 -->
# Operations Runbooks

This guide outlines emergency procedures and operational runbooks for maintaining a production deployment of BaselithCore.

## Emergency Procedures

### Database Restoration

If the primary database is corrupted or data is lost, you can restore from a backup using the provided shell script.

**Prerequisites:**

- Ensure you have a valid SQL backup file covering your desired point-in-time state.
- Ensure Docker Compose is running.

**Steps:**

1. Locate your backup file (e.g., `backup_2023-11-01.sql`).
2. Run the restoration script from the project root:

   ```bash
   ./scripts/restore-db.sh /path/to/backup_2023-11-01.sql
   ```

3. The script handles both plain `.sql` and gzipped `.sql.gz` backups
   (it decompresses `.gz` in-stream).

The script runs from any directory. It reads the stack's variables from
`configs/.env.production` (`ENV_FILE` names another file) and takes the database
name and user from the postgres container.

The target database must be empty: one that holds tables is refused before
anything is written ([how to make room](#restore-procedure-production)). A
damaged or cut-short backup file is refused too. The restore runs as one
transaction and stops at the first SQL error (`ON_ERROR_STOP`), so a dump that
does not apply cleanly leaves the target untouched and the script exits non-zero
instead of reporting success over a half-restored database.

Outside Docker Compose (a managed Postgres, a `kubectl port-forward` to the
chart's database), add `--direct`: the script then restores into whatever the
libpq environment names, using the local `psql`:

```bash
PGHOST=127.0.0.1 PGPORT=5432 PGUSER=baselithcore PGPASSWORD=... PGDATABASE=baselithcore_restored \
  ./scripts/restore-db.sh /path/to/backup_20261010_020000.sql.gz --direct
```

Use a `psql` at least as new as the `pg_dump` that wrote the file; the Helm
CronJob dumps with `backup.image` (`postgres:16-alpine`), and the nightly drill
restores with that same image.

### Stopping agents that must not go on

An agent that is doing damage is stopped first and understood afterwards. With an
admin API key of the platform tenant:

```bash
curl -X POST https://api.example.com/v1/run-stops -H "X-API-Key: $ADMIN_KEY" \
  -H "Content-Type: application/json" -d '{"scope": "global", "reason": "…"}'
```

`200` means that every process confirmed it. `409` `stop_not_confirmed` means that
the stop is in force but the runs named in the message may go on: restart the
processes that did not answer, workers included. Narrow it with `"scope": "tenant"` or
`"agent"`, and lift it with `DELETE /v1/run-stops/{stop_id}`. It needs
`BASELITH_RUN_EVENTS_BRIDGE=redis` on the API and on the workers, which the Helm chart
and the Compose stacks set ([REST › Stop runs without their ids](../api/rest.md#stop-runs-without-their-ids)).

### Handling High Error Rate Alerts

When Prometheus triggers a **HighErrorRate** alert (HTTP 5xx > 5%, and more than two of them in 5 minutes):

1. Check the logs for the `api` and `worker` services:

   ```bash
   docker compose --env-file configs/.env.production -f compose.prod.yaml logs --tail 200 api worker
   ```

2. Identify the source of the 5xx errors. Common causes include:
   - External provider failures (e.g., OpenAI API down).
   - Database connection limits exhausted.
3. If an external provider is down, the Circuit Breaker should open automatically and fail fast. Monitor the logs for `Circuit <name>: CLOSED -> OPEN` (or `Circuit <name>: HALF_OPEN -> OPEN` when a probe fails) warnings.
4. Scale up the `api` or `worker` services if the load is overwhelming the components.

### Handling Chat Failure Alerts

When Prometheus triggers **ChatFailureRatioHigh** (or **BaselithcoreChatFailureRatio** from the
Helm chart), chats are answered HTTP 200 with `error: true`. No HTTP alert fires with it.

1. Split the failures by reason:

   ```promql
   sum by (reason) (rate(mas_chat_request_errors_total[5m]))
   ```

2. `provider_unavailable`: the model provider, or another service the answer needs, does not
   answer. Check `mas_llm_errors_total` by `model` and `error_type`, the provider's status page and
   the credential. Configure a fallback chain if there is none.
3. `run_failed`: the provider answers and the run breaks. Search the `api` and `worker` logs for
   the `run_id` of a failed chat (it is in the response body).

### Handling API Latency Alerts

When Prometheus triggers a **HighApiLatency** alert (P95 > 2s):

1. Investigate the Jaeger traces on `http://localhost:16686` to identify the bottleneck.
2. If vector searches are slow, inspect the Qdrant container logs and consider scaling resources.
3. If LLM generation is slow, consider switching to a fallback provider or a faster model.

### Rate Limits and Circuit Breakers

BaselithCore uses circuit breakers to protect against cascading failures from external dependencies (LLMs, VectorStores).

- **Symptoms of an Open Circuit:** Immediate failures without waiting for a timeout when calling the affected service.
- **Resolution:**
    - Circuit breakers will automatically transition to the `HALF_OPEN` state after the configured timeout period and probe the external service.
    - If the service is healthy again, the circuit breaker resets to "CLOSED".
    - If issues persist, check the provider's status page.

## Rolling back a release

Going back to the previous version changes the **code**. The database keeps the
schema the newer release gave it, and that is the intended state: migrations add
tables, columns and indexes, and the older code does not look at them. Take the
steps below in order and stop at the first one that gives you a working service.

Take a [backup](#backups) first, whatever the state of the service.

### 1. Return to the older code, keep the schema

**To a release later than 1.10.0** nothing else is needed. At startup, and in
`baselith db migrate`, the older code finds a schema from a later release,
applies nothing and logs `database_schema_newer_than_package` with both
revisions.

**To 1.10.0 or earlier**, turn the migrations off first. Those releases try to
migrate a revision they do not know and stop with
`Can't locate revision identified by '…'`: the API does not start when a plugin
requires Postgres, and the Helm migration Job fails.

=== "Docker Compose"

    ```bash
    # In configs/.env.production, before going back to 1.10.0 or earlier:
    #   DB_MIGRATIONS_ON_STARTUP=false
    git checkout v1.10.0
    docker compose --env-file configs/.env.production -f compose.prod.yaml up -d --build api worker
    ```

    The same setting is needed before `baselith update rollback core` to one of
    these releases. An image started through `deploy/docker/core-entrypoint.sh`
    also needs `BASELITH_RUN_MIGRATIONS=false`.

=== "Helm"

    ```bash
    # Back to the previous revision of the release. Helm does not run the
    # pre-upgrade migration Job here, and the pods keep their startup migrations off.
    helm rollback <release>

    # Or forward to an older image: take the Job out, and keep the pods from
    # migrating in its place.
    helm upgrade <release> deploy/helm/baselithcore --reuse-values \
      --set image.tag=1.10.0 \
      --set migrations.enabled=false \
      --set-string config.DB_MIGRATIONS_ON_STARTUP=false
    ```

    If you pin `image.digest`, set the older image's digest instead: it wins over
    the tag.

=== "pip"

    ```bash
    export DB_MIGRATIONS_ON_STARTUP=false   # only for 1.10.0 or earlier
    pip install "baselith-core==1.10.0"
    ```

Then check that `GET /health/ready` answers 200 and that the log says the schema
"is newer than this package's head". **Remove these settings when you upgrade
again**, or the next release's migrations will not run; in production the API
then refuses to start and says so.

### 2. Downgrade the schema, only if the older code fails on it

A downgrade deletes what the newer migrations added, **with the data in it**. Run
it with the *newer* package: the older one does not contain the steps. Stop the
API and the worker first, because the `alembic` command does not take the
migration lock.

| Going back to | Revision | The downgrade deletes |
| --- | --- | --- |
| 1.10.0 | `022_outbox_dead_index` | the resume counter of checkpoints |
| 1.8.0, 1.9.0 | `019_checkpoint_data_lz4` | also the stored user memories and their settings |
| 1.6.0, 1.7.0 | `016_webhook_outbox` | also the tenant of each checkpoint history row, and its row-level-security policy |

```bash
alias stack='docker compose --env-file configs/.env.production -f compose.prod.yaml'

# Before `git checkout`, while the newer image is still the one built here
stack stop api worker
stack run --rm --no-deps api alembic downgrade 022_outbox_dead_index
```

From a checkout of the newer release, with the `DB_*` variables set, the command
is `alembic downgrade 022_outbox_dead_index`. Use the owner of the tables, not
the runtime role. After a downgrade the older code is at its own head, so
`DB_MIGRATIONS_ON_STARTUP=false` is no longer needed.

### 3. Restore the backup, as the last resort

Everything written since the backup is lost. Follow the
[restore procedure](#restore-procedure-production) with the dump taken before the
upgrade, and start the older release on it.

### When the log says `database_schema_revision_unknown`

The database carries a revision that is neither in this package nor from a later
release, and the migration is refused. In production the API does not start
(`DB_SCHEMA_CHECK=strict`). Do not force it: look at the value first.

```sql
SELECT version_num FROM alembic_version;
```

Usual causes: the service points at another application's database, the row was
edited by hand, or a build with its own migrations ran here. Restore the right
revision if you know which schema is there, otherwise restore a backup.

The package can only compare numbers. A revision counts as later when the number
it starts with (`024_…`) is higher than the packaged head's. An invented id with a
high number passes for a later release, and nothing checks that the tables match.

## Disaster Recovery

### Backups

- **Docker Compose:** `scripts/backup-db.sh` dumps the database to
  `/backups/postgres` (`BACKUP_DIR` names another directory) and prunes dumps
  older than 30 days. Schedule it with cron:
  [the line to use](deployment.md#database-backups).
- **Kubernetes:** enable the chart's backup CronJob — `backup.enabled=true`
  (daily 02:00 by default, configurable `backup.schedule` / `backup.retentionDays`).
  Point `backup.volume` at a PVC and sync it offsite (object storage) for true DR.
  The Job waits up to `backup.waitForDatabaseSeconds` (300s) for Postgres to
  answer before dumping: a CronJob replays the schedules it missed as soon as a
  cluster comes back, so the nightly run routinely starts mid-boot, ahead of the
  CoreDNS that has to resolve the database for it — and `pg_dump` exits on the
  first `could not translate host name`. `backup.activeDeadlineSeconds` (1h)
  bounds the run, which `concurrencyPolicy: Forbid` makes mandatory: a Job that
  hangs forever is not a slow backup, it is the end of all of them.

### Verify backups (don't trust untested backups)

```bash
# Fast integrity check (gzip CRC + non-empty + SQL sanity)
./scripts/verify-backup.sh /backups/postgres/backup_20260606_020000.sql.gz

# Full restore drill into a throwaway container + sanity query
./scripts/verify-backup.sh /backups/postgres/backup_20260606_020000.sql.gz --drill
```

Run the `--drill` verification at least monthly; it both proves restorability
and measures your real RTO (its wall-clock time). The drill restores as a
throwaway `drill` role, in `postgres:16-alpine`: a database that uses the pgvector
extension needs `PG_IMAGE=pgvector/pgvector:pg16` in front of the command. With
that role the dump's `ALTER ... OWNER TO <role>` statements are
expected to fail and are counted, not fatal; any other SQL error fails the
drill, however many tables happened to land.

### Nightly restore drill (CI)

The `restore_drill` job in `.github/workflows/nightly.yml` proves, every night,
that the backup path the chart ships restores. It migrates a fresh Postgres
(the same `pgvector/pgvector:0.8.1-pg16` image CI uses), seeds known rows
(unicode, NULLs, JSONB, a foreign key, a sequence advanced past its rows),
renders the chart with `backup.enabled=true` and runs the `pg-backup`
container's own script in the chart's own image, runs
`scripts/verify-backup.sh` (both levels) on the dump, restores it into a new
database with `scripts/restore-db.sh --direct`, and fails unless the restored
database equals the source: every table's row count and content checksum,
columns, constraints, indexes, row-level-security flags and policies, sequence
positions and extensions. The steps are subcommands of
`scripts/backup_restore_drill.py` (`seed`, `backup`, `restore`, `compare`), so
the drill runs locally against any Postgres with Docker and `helm` installed.
It covers Postgres only; Qdrant snapshots and graph backups are not drilled.

### RTO / RPO targets

| Metric | Target | Driven by |
|---|---|---|
| **RPO** (max data loss) | ≤ 24h (default) | backup frequency — tighten `backup.schedule` (e.g. hourly) for a smaller RPO |
| **RTO** (time to restore) | ≤ 1h | measured by the restore drill; depends on dump size + provisioning |

For sub-hour RPO, complement dumps with Postgres WAL archiving / PITR or a
managed Postgres with continuous backup.

### Restore procedure (production)

1. Provision an empty target. In Compose, stop the services that write, set the
   current database aside under another name and create a new one:

   ```bash
   alias stack='docker compose --env-file configs/.env.production -f compose.prod.yaml'

   stack stop api worker
   stack exec -T postgres sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d postgres \
     -c "ALTER DATABASE \"$POSTGRES_DB\" RENAME TO \"${POSTGRES_DB}_before_restore\"" \
     && createdb -U "$POSTGRES_USER" "$POSTGRES_DB"'
   ```

   Drop the renamed database once the restored one is verified.
2. `./scripts/restore-db.sh <backup.sql.gz>` (Compose), or
   `./scripts/restore-db.sh <backup.sql.gz> --direct` with the `PG*` variables
   pointing at the managed instance.
3. Run the migrations if the dump predates the current schema:
   `baselith db migrate`, or simply start the API — with
   `DB_MIGRATIONS_ON_STARTUP=true` (the default) the lifespan runs the upgrade
   itself.
4. Start the services again (`stack up -d api worker`) and verify readiness: `GET /health/ready` returns 200.

## Routine Maintenance

- Keep the system updated with latest security patches.
- Periodically review Prometheus metrics and adjust alert thresholds as needed.
- Run `./scripts/verify-backup.sh --drill` monthly; full restore rehearsal quarterly.
  The nightly `restore_drill` job rehearses the restore path itself; it does
  not replace drilling your own dumps, from your own volume or bucket.
