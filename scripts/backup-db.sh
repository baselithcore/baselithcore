#!/usr/bin/env bash
#
# backup-db.sh — dump the database of the compose.prod.yaml stack.
#
# Usage, from any directory and with no environment (cron):
#   /opt/baselith/scripts/backup-db.sh
#
# Writes BACKUP_DIR/backup_<date>.sql.gz (default /backups/postgres) and deletes
# dumps older than 30 days. Everything else comes from the stack itself:
# compose.prod.yaml next to this script's directory, its variables from ENV_FILE
# (default configs/.env.production), and the database name and user from the
# running postgres container. Values that exist only in an interactive shell are
# not seen by cron: they have to be written in ENV_FILE.

# `pipefail` is not decorative here: without it `set -e` only sees gzip's exit
# status, so a pg_dump that dies mid-pipe leaves the script printing "Backup
# created successfully" over a 20-byte gzip of nothing — and exiting 0, which
# is what any cron wrapper reports on.
set -euo pipefail

# cron starts with a minimal PATH, or none; docker may live outside it.
export PATH="${PATH:+$PATH:}/usr/local/bin:/usr/bin:/bin"

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$ROOT_DIR/configs/.env.production}"
BACKUP_DIR="${BACKUP_DIR:-/backups/postgres}"
DATE=$(date +%Y%m%d_%H%M%S)

mkdir -p "$BACKUP_DIR"

echo "Starting database backup at $DATE"

# Dumped to a temporary name and renamed only once the dump is known complete.
# Writing straight to the final name leaves a broken dump behind on failure —
# newer than every real backup, kept for the whole retention window, and picked
# first by anyone restoring "the latest". A failed backup must look like a
# missing one.
OUT="${BACKUP_DIR}/backup_${DATE}.sql.gz"
TMP="${BACKUP_DIR}/.backup_${DATE}.sql.gz.partial"
trap 'rm -f "${TMP}"' EXIT

# The single quotes are deliberate: the container knows which user and database
# it was created with, so nothing here can disagree with DB_USER and DB_NAME.
# shellcheck disable=SC2016
docker compose --env-file "$ENV_FILE" -f "$ROOT_DIR/compose.prod.yaml" \
  exec -T postgres sh -c 'exec pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' \
  </dev/null | gzip > "${TMP}"

# An exit status of 0 says the pipe ended well, not that all of the dump came
# through it. pg_dump signs off with this line.
if ! gunzip -c "${TMP}" \
  | LC_ALL=C awk '/^-- PostgreSQL database dump complete/ {ok = 1} END {exit !ok}'; then
  echo "Error: the dump is incomplete; no backup was written." >&2
  exit 1
fi
mv "${TMP}" "${OUT}"

echo "Backup created successfully at ${OUT}"

# Retain last 30 days of backups and delete older
find "${BACKUP_DIR}" -name "backup_*.sql.gz" -mtime +30 -delete
# Partials from runs killed before the trap could fire (reboot, SIGKILL).
find "${BACKUP_DIR}" -name ".backup_*.sql.gz.partial" -mmin +60 -delete
echo "Old backups cleaned. Finished."
