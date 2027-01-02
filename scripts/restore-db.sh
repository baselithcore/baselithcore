#!/usr/bin/env bash

# restore-db.sh
# Restore a PostgreSQL backup: plain SQL, or the gzipped dump (.sql.gz) that
# backup-db.sh and the Helm backup CronJob write.
#
# Usage:
#   ./restore-db.sh <backup_file>            # into the compose.prod.yaml postgres service
#   ./restore-db.sh <backup_file> --direct   # into the database the libpq environment
#                                            # names (PGHOST, PGPORT, PGUSER, PGPASSWORD,
#                                            # PGDATABASE): a managed instance, a
#                                            # `kubectl port-forward`, the nightly drill
#
# Like backup-db.sh, the compose mode runs from any directory: it reads the
# stack's variables from ENV_FILE (default configs/.env.production) and the
# database name and user from the postgres container.
#
# The target database must be empty: one that holds tables is refused before
# anything is written. So is a file that is not a complete dump — psql would
# commit the part it received. The restore stops at the first SQL error and runs
# as one transaction, so a failed restore leaves the target untouched and exits
# non-zero — psql's default is to report the error, carry on with the next
# statement and exit 0, which turned a half-applied restore into "Database
# restoration completed successfully".

set -euo pipefail

BACKUP_FILE="${1:-}"
MODE="compose"
[[ "${2:-}" == "--direct" ]] && MODE="direct"

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$ROOT_DIR/configs/.env.production}"

if [ -z "$BACKUP_FILE" ]; then
  echo "Usage: ./restore-db.sh <path_to_backup_file.sql[.gz]> [--direct]" >&2
  exit 1
fi

if [ ! -f "$BACKUP_FILE" ]; then
  echo "Error: Backup file '$BACKUP_FILE' does not exist." >&2
  exit 1
fi

# Every statement goes through these flags.
PSQL_RESTORE_FLAGS=(-v ON_ERROR_STOP=1 --single-transaction --quiet -X -At)

read_backup() {
  if [[ "$BACKUP_FILE" == *.gz ]]; then
    gunzip -c "$BACKUP_FILE"
  else
    cat "$BACKUP_FILE"
  fi
}

# A command inside the postgres container, as the role and on the database the
# container was created with; further arguments become its "$@". -T: there may be
# no terminal, and stdin is a dump.
in_postgres() {
  local command="$1"
  shift
  docker compose --env-file "$ENV_FILE" -f "$ROOT_DIR/compose.prod.yaml" \
    exec -T postgres sh -c "$command" sh "$@"
}

# The single quotes below are deliberate: the container expands the names.
# shellcheck disable=SC2016
ready() {
  if [[ "$MODE" == "direct" ]]; then
    pg_isready -q
  else
    in_postgres 'exec pg_isready -q -U "$POSTGRES_USER" -d "$POSTGRES_DB"' </dev/null
  fi
}

# `-f -` rather than a bare stdin: --single-transaction is documented for -f/-c input.
# shellcheck disable=SC2016
run_sql() {
  if [[ "$MODE" == "direct" ]]; then
    psql "${PSQL_RESTORE_FLAGS[@]}" -f -
  else
    in_postgres 'exec psql "$@" -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f -' "${PSQL_RESTORE_FLAGS[@]}"
  fi
}

echo "Starting database restoration from $BACKUP_FILE (mode: $MODE)..."

# Exit status 0 unless the file cannot be read to its end, or is a pg_dump file
# without the line pg_dump signs off with.
if ! read_backup | LC_ALL=C awk '
  /^-- PostgreSQL database dump$/ {dump = 1}
  /^-- PostgreSQL database dump complete/ {complete = 1}
  END {exit (NR == 0 || (dump && !complete))}'; then
  echo "Error: '$BACKUP_FILE' is empty, damaged or cut short; nothing was restored." >&2
  exit 1
fi

if [[ "$MODE" == "compose" ]]; then
  # A missing variable or file is not something to wait for.
  docker compose --env-file "$ENV_FILE" -f "$ROOT_DIR/compose.prod.yaml" config --quiet
fi
echo "Waiting for postgres to be ready..."
for _ in $(seq 1 30); do
  if ready 2>/dev/null; then break; fi
  sleep 2
done
# Once more, outside the condition: a failure now shows its reason and stops.
ready

# Tables owned by an extension do not count: they come with CREATE EXTENSION.
EXISTING=$(run_sql <<'SQL'
SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p') AND n.nspname <> 'information_schema'
  AND n.nspname NOT LIKE 'pg\_%'
  AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
                  AND d.objid = c.oid AND d.deptype = 'e');
SQL
)
if [[ "$EXISTING" != "0" ]]; then
  echo "Error: the target database is not empty ($EXISTING tables); nothing was restored." >&2
  echo "Restore into a new database, or rename the current one first: see 'Restore procedure' in the operations runbook." >&2
  exit 1
fi

read_backup | run_sql >/dev/null

echo "Database restoration completed successfully."
