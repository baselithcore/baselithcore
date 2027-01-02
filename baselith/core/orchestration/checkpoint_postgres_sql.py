"""SQL for :mod:`baselith.core.orchestration.checkpoint_postgres`.

Split out for the module size cap. The schema DDL stays in
``checkpoint_postgres`` itself: ``tests/unit/test_schema_ownership.py`` pins
which modules may create Postgres tables.

Every write here is a **compare-and-swap** on the ``version`` column: the
statement matches only while the stored version still equals the writer's, so
a writer holding a stale copy changes nothing and the store raises
``CheckpointConflictError``. It is also **fenced on the lease owner**: a write
matches only a row that is unowned or owned by the writer. A replica that
lost its lease and reloads the row (so its version is current again) still
cannot write over the new owner's run, or take it back; taking a run over
goes through the claim, which checks the lease and bumps the version. The
``version``, ``owner``, ``lease_expires_at`` and ``resume_attempts`` columns are
authoritative over the copies inside ``data``: the lease statements update only
the columns.

**Lease times are on the database clock.** ``lease_expires_at`` is written as
``now()`` on the server plus a *duration* and read back as the duration still
left, never as an absolute time taken from a replica. Every replica therefore
measures every lease against the same clock, and a replica whose own clock is
off by more than a lease length can neither steal a live run (its "now" would
say the lease had expired) nor keep a dead one locked. In-process values stay
on the local clock: the store converts at the boundary (see
``checkpoint_postgres``), and durations are clock-independent.
"""

from __future__ import annotations

from typing import Any

from baselith.core.orchestration.checkpoint import STATUS_RUNNING
from baselith.core.orchestration.checkpoint_erasure import RUN_IS_NOT_HELD

# The database clock below is spelled out in every statement, as
# ``EXTRACT(EPOCH FROM now())::float8`` (Unix seconds; ``EXTRACT`` returns
# ``numeric`` on PostgreSQL 14+ and the cast keeps the arithmetic in the
# column's ``double precision``), rather than spliced in: the statements stay
# literals, which is what the SQL-injection lint can verify. Reads return
# ``lease_remaining`` — the seconds left on the lease by that clock, negative
# once expired, NULL when unowned — in place of the absolute expiry.

_HISTORY_INSERT = """
INSERT INTO agent_checkpoint_history
    (run_id, version, status, step, data, tenant_id)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT (run_id, version) DO NOTHING
"""

# Snapshot for the save_step fast-path: copy the just-patched live row
# server-side, so no full-data payload crosses the wire and the O(n) write
# property of save_step is preserved.
_HISTORY_SNAPSHOT_FROM_LIVE = """
INSERT INTO agent_checkpoint_history
    (run_id, version, status, step, data, tenant_id)
SELECT run_id, version, status, COALESCE((data->>'step')::int, 0), data, tenant_id
FROM agent_checkpoints WHERE run_id = %s
ON CONFLICT (run_id, version) DO NOTHING
"""

# Keep only the newest N snapshots per run.
_HISTORY_TRIM = """
DELETE FROM agent_checkpoint_history
WHERE run_id = %s AND version < (
    SELECT COALESCE(MIN(version), 0) FROM (
        SELECT version FROM agent_checkpoint_history
        WHERE run_id = %s ORDER BY version DESC LIMIT %s
    ) AS newest
)
"""

_HISTORY_LIST = """
SELECT version, status, step,
       COALESCE((data->>'updated_at')::float8, EXTRACT(EPOCH FROM created_at))
           AS updated_at
FROM agent_checkpoint_history WHERE run_id = %s ORDER BY version ASC
"""

_HISTORY_LOAD = """
SELECT data FROM agent_checkpoint_history WHERE run_id = %s AND version = %s
"""

# Insert a new run, or overwrite it while the stored version is the expected
# one. ``DO UPDATE ... WHERE`` leaves a conflicting row untouched (rowcount 0).
# The lease parameter is the seconds LEFT on it (NULL keeps it NULL).
_UPSERT = """
INSERT INTO agent_checkpoints
    (run_id, tenant_id, status, data, version, owner, lease_expires_at,
     resume_attempts, updated_at)
VALUES (%s, %s, %s, %s, %s, %s,
        EXTRACT(EPOCH FROM now())::float8 + %s::float8, %s, NOW())
ON CONFLICT (run_id) DO UPDATE SET
    tenant_id = EXCLUDED.tenant_id,
    status = EXCLUDED.status,
    data = EXCLUDED.data,
    version = EXCLUDED.version,
    owner = EXCLUDED.owner,
    lease_expires_at = EXCLUDED.lease_expires_at,
    resume_attempts = EXCLUDED.resume_attempts,
    updated_at = NOW()
WHERE agent_checkpoints.version = %s
  AND (agent_checkpoints.owner IS NULL OR agent_checkpoints.owner = %s)
"""

# Incremental step write: the new step entry and trajectory element are the
# only per-step payload; every other top-level field (budget, plugin_data,
# inputs, status, …) is merged in with ``||`` so a later load() sees exactly
# what a full save() would have produced. The jsonb_set calls apply to the
# merged value; the trajectory append reads the OLD column value, which ``||``
# never touches (the head carries no trajectory).
_STEP_UPDATE = """
UPDATE agent_checkpoints SET
    data = jsonb_set(
        jsonb_set(
            data || %s::jsonb,
            ARRAY['steps', %s], %s::jsonb, true
        ),
        '{trajectory}',
        COALESCE(data->'trajectory', '[]'::jsonb) || %s::jsonb,
        true
    ),
    status = %s,
    version = %s,
    owner = %s,
    lease_expires_at = EXTRACT(EPOCH FROM now())::float8 + %s::float8,
    resume_attempts = %s,
    updated_at = NOW()
WHERE run_id = %s AND version = %s AND (owner IS NULL OR owner = %s)
"""

_LOAD = """
SELECT data, version, owner, resume_attempts,
       lease_expires_at - EXTRACT(EPOCH FROM now())::float8 AS lease_remaining
FROM agent_checkpoints WHERE run_id = %s
"""

# Take the lease when the run is unowned, expired, or already ours. Taking
# over from another owner bumps the version (fencing); in a SET list the
# right-hand ``owner`` is the row's old value. Both the new expiry and the
# "has it expired" test read the database clock; the two float parameters are
# the lease length and a clock shift that is 0 outside tests (``now=``). The
# increment is 1 for a claim of the recovery sweep and 0 for any other.
_CLAIM = """
UPDATE agent_checkpoints SET
    version = CASE WHEN owner IS DISTINCT FROM %s THEN version + 1 ELSE version END,
    owner = %s,
    lease_expires_at = EXTRACT(EPOCH FROM now())::float8 + %s::float8,
    resume_attempts = resume_attempts + %s
WHERE run_id = %s
  AND (owner IS NULL OR owner = %s
       OR lease_expires_at IS NULL
       OR lease_expires_at <= EXTRACT(EPOCH FROM now())::float8 + %s::float8)
RETURNING data, version, owner, resume_attempts,
          lease_expires_at - EXTRACT(EPOCH FROM now())::float8 AS lease_remaining
"""

_RENEW = """
UPDATE agent_checkpoints
SET lease_expires_at = EXTRACT(EPOCH FROM now())::float8 + %s::float8
WHERE run_id = %s AND owner = %s
"""

_RELEASE = """
UPDATE agent_checkpoints SET owner = NULL, lease_expires_at = NULL
WHERE run_id = %s AND owner = %s
"""

# A recovery claim that re-entered nothing: the lease and the count go back.
_CANCEL_RESUME = """
UPDATE agent_checkpoints SET owner = NULL, lease_expires_at = NULL,
    resume_attempts = GREATEST(resume_attempts - 1, 0)
WHERE run_id = %s AND owner = %s
"""

# Run listing for operator/read surfaces: any status, newest first. The live
# row is the source (history rows are per-version copies of the same run).
#
# Two costs are designed out here. The heavy keys ``summarize_run`` discards
# anyway (``steps``, ``trajectory``, ``plugin_data``, ``answer``) are stripped
# server-side, so a 500-run page no longer ships every tool output of every run
# to be parsed and thrown away (seeded runs: 427 kB -> 94 kB per page); only
# the trajectory's length crosses the wire. And the filters are appended only
# when given, instead of the ``(%s IS NULL OR col = %s)`` catch-all: once
# psycopg prepares the statement (5th execution) Postgres may switch to a
# generic plan, and a generic plan cannot use an index for a predicate that
# might be ``NULL`` — EXPLAIN showed a seq scan over every tenant's runs.
#
# A third: the page is chosen first, in a subquery that carries the document
# untouched, and only its rows are projected. Written as one flat statement,
# Postgres evaluates the select list *below* the sort, so it read and decoded
# the whole document of every run the filters matched in order to keep the
# newest fifty (5,000 runs of 63 kB: 165,182 buffers, against 1,705 this way).
_RUN_LIST_SELECT = (
    "SELECT data - 'steps' - 'trajectory' - 'plugin_data' - 'answer' "
    "- 'inputs' - 'notes' AS data, "
    "EXTRACT(EPOCH FROM updated_at)::float8 AS listed_at, "
    "CASE WHEN jsonb_typeof(data->'trajectory') = 'array' "
    "THEN jsonb_array_length(data->'trajectory') ELSE 0 END AS trajectory_length "
    "FROM ("
)
_RUN_LIST_PAGE = "SELECT data, updated_at, run_id FROM agent_checkpoints"
_RUN_LIST_ORDER = " ORDER BY updated_at DESC, run_id DESC"


def _run_list_query(
    tenant_id: str | None,
    status: str | None,
    limit: int,
    before: tuple[float, str] | None = None,
) -> tuple[str, list[Any]]:
    """Build the run-listing statement with only the filters actually given.

    The keyset is on the column, the order's own clock, and not on the stamp in
    the document: the two are written by different machines.
    """
    where: list[str] = []
    params: list[Any] = []
    if tenant_id is not None:
        where.append("tenant_id = %s")
        params.append(tenant_id)
    if status is not None:
        where.append("status = %s")
        params.append(status)
    if before is not None:
        where.append("(updated_at, run_id) < (to_timestamp(%s), %s)")
        params.extend(before)
    page = _RUN_LIST_PAGE
    if where:
        page += " WHERE " + " AND ".join(where)
    params.append(limit)
    page += _RUN_LIST_ORDER + " LIMIT %s"
    return _RUN_LIST_SELECT + page + ") AS page" + _RUN_LIST_ORDER, params


# The runs crash recovery and the approvals surface look for. The predicate is
# spelled out in the statement rather than bound as ``status = ANY(%s)`` on
# purpose: it must match ``ix_agent_checkpoints_live`` (migration 018) *as text*,
# because the planner uses a partial index only when it can prove the query
# implies the index predicate, and it cannot for a bound array once psycopg's
# prepared statement switches to a generic plan (measured: a seq scan over every
# finished run instead of a read of the few live ones).
# ``tests/unit/core/orchestration/test_checkpoint_live_index.py`` pins the text
# against ``RESUMABLE_STATUSES`` and against the migration. ``running`` sorts
# first (``status <> 'running'`` is false for it), oldest first within a status.
_RESUMABLE_ALL = (
    "SELECT run_id FROM agent_checkpoints "
    "WHERE status IN ('running', 'awaiting_approval') "
    "ORDER BY (status <> %s), updated_at ASC LIMIT %s"
)
_RESUMABLE_TENANT = (
    "SELECT run_id FROM agent_checkpoints "
    "WHERE status IN ('running', 'awaiting_approval') AND tenant_id = %s "
    "ORDER BY (status <> %s), updated_at ASC LIMIT %s"
)


def _resumable_query(tenant_id: str | None, limit: int) -> tuple[str, list[Any]]:
    """The resumable-run page statement and its parameters."""
    if tenant_id is None:
        return _RESUMABLE_ALL, [STATUS_RUNNING, limit]
    return _RESUMABLE_TENANT, [tenant_id, STATUS_RUNNING, limit]


# Several runs in one statement (the approvals listing, a subject export), the
# same columns ``_LOAD`` returns; the run id travels inside the document.
_LOAD_MANY = """
SELECT data, version, owner, resume_attempts,
       lease_expires_at - EXTRACT(EPOCH FROM now())::float8 AS lease_remaining
FROM agent_checkpoints WHERE run_id = ANY(%s)
"""

# What the recovery sweeps need to know about a page of runs, without shipping
# their documents. ``jsonb_to_record`` reads each document once (a document is
# TOASTed and compressed, and every ``data -> ...`` expression would detoast it
# again) and hands back only the two top-level keys the sweeps use; the lease is
# measured on the database clock, as in ``_LOAD``.
_RUN_STATES = """
SELECT c.run_id, c.tenant_id, c.status, c.owner, c.resume_attempts,
       c.lease_expires_at - EXTRACT(EPOCH FROM now())::float8 AS lease_remaining,
       d.updated_at AS doc_updated_at,
       d.plugin_data -> 'loop_last_progress_at' AS loop_progress,
       d.plugin_data -> 'yielded_for_shutdown' AS yielded,
       COALESCE(d.intent, '') <> ''
           OR COALESCE(d.inputs, '{}') NOT IN ('{}', 'null') AS orchestrated
FROM agent_checkpoints AS c
CROSS JOIN LATERAL jsonb_to_record(c.data)
    AS d(updated_at jsonb, plugin_data jsonb, intent text, inputs jsonb)
WHERE c.run_id = ANY(%s)
"""

# Retention of finished runs (``RETENTION_CHECKPOINT_DAYS``): one bounded batch
# per statement, the batch size bound as the final ``LIMIT %s``. Only terminal
# statuses are named, positively, so a ``running`` or ``awaiting_approval`` run
# can never match whatever its age; the status test is repeated on the outer
# delete so that a row which changed between the two reads is not removed, and a
# run whose lease has not run out is left alone. ``FOR UPDATE SKIP LOCKED`` keeps
# the batch away from a row a worker is writing right now. The snapshots go in
# the same statement, so a crash cannot leave history without its run. Binds the
# age, the keys under a destruction hold twice, and the batch size. What is
# spliced in is a constant.
_PURGE_TERMINAL = f"""
WITH doomed AS (
    SELECT run_id FROM agent_checkpoints AS c
    WHERE status IN ('completed', 'failed')
      AND updated_at < now() - make_interval(secs => %s)
      AND (lease_expires_at IS NULL
           OR lease_expires_at < EXTRACT(EPOCH FROM now())::float8)
      AND {RUN_IS_NOT_HELD}
    LIMIT %s
    FOR UPDATE SKIP LOCKED
), snapshots AS (
    DELETE FROM agent_checkpoint_history
    WHERE run_id IN (SELECT run_id FROM doomed)
)
DELETE FROM agent_checkpoints
WHERE run_id IN (SELECT run_id FROM doomed)
  AND status IN ('completed', 'failed')
"""  # noqa: S608  # nosec B608 - constants only
