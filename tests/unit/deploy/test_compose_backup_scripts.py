"""``backup-db.sh`` and ``restore-db.sh``, run the way the documentation says.

The documented cron line is read out of ``deployment.md`` and run from ``/``
with cron's near-empty environment, against a checkout made of the real scripts
and stand-ins for ``docker``, ``pg_dump`` and ``psql``. The stand-in ``docker``
refuses what Docker Compose refuses: a compose file it cannot find and an
unset required variable.

What stands on real servers is the nightly restore drill.
"""

from __future__ import annotations

import gzip
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
DEPLOYMENT_MD = REPO_ROOT / "mkdocs-site" / "docs" / "advanced" / "deployment.md"

DUMP = (
    "--\n-- PostgreSQL database dump\n--\n\nCREATE TABLE t (v text);\n"
    "COPY t (v) FROM stdin;\nkept row\n\\.\n\n--\n"
    "-- PostgreSQL database dump complete\n--\n\n"
)

_DOCKER = """#!/bin/sh
env_file= file=
[ "$1" = compose ] || exit 64
shift
while :; do case "$1" in
  --env-file) env_file=$2; shift 2 ;;
  -f) file=$2; shift 2 ;;
  *) break ;;
esac; done
[ -f "$file" ] || { echo "open $file: no such file" >&2; exit 14; }
grep -q '^DB_PASSWORD=' "$env_file" 2>/dev/null || {
  echo 'required variable DB_PASSWORD is missing a value' >&2; exit 15; }
[ "$1" = config ] && exit 0
[ "$1 $2 $3" = "exec -T postgres" ] || exit 64
shift 3
exec env POSTGRES_USER=shopkeeper POSTGRES_DB=my-shop "$@"
"""
_PG_DUMP = """#!/bin/sh
echo "$*" > "$STATE/pg_dump.args"
cat "$STATE/dump"
exit "$(cat "$STATE/pg_dump.rc")"
"""
_PSQL = """#!/bin/sh
echo "$*" > "$STATE/psql.args"
sql=$(cat)
case "$sql" in
  *"FROM pg_class"*) cat "$STATE/tables" ;;
  *) printf '%s\\n' "$sql" > "$STATE/restored" ;;
esac
"""


@dataclass
class Host:
    root: Path
    state: Path
    backups: Path
    log: Path
    env: dict[str, str]

    def sh(self, line: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/sh", "-c", line],
            cwd="/",
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def cron(self) -> int:
        match = re.search(
            r"^0 2 \* \* \* (.*backup-db\.sh.*)$",
            DEPLOYMENT_MD.read_text(encoding="utf-8"),
            re.M,
        )
        assert match is not None, "deployment.md no longer documents the cron line"
        line = match[1].replace("/opt/baselith", str(self.root))
        return self.sh(line.replace("/var/log/backup.log", str(self.log))).returncode

    def restore(self, file: Path, *args: str) -> subprocess.CompletedProcess[str]:
        script = self.root / "scripts" / "restore-db.sh"
        return self.sh(" ".join([str(script), str(file), *args]))

    def files(self) -> list[str]:
        return sorted(path.name for path in self.backups.iterdir())


@pytest.fixture
def host(tmp_path: Path) -> Host:
    root, state, bin_dir = (tmp_path / name for name in ("checkout", "state", "bin"))
    for directory in (root / "scripts", root / "configs", state, bin_dir):
        directory.mkdir(parents=True)
    for name in ("backup-db.sh", "restore-db.sh"):
        shutil.copy2(REPO_ROOT / "scripts" / name, root / "scripts" / name)
    (root / "compose.prod.yaml").write_text("services: {}\n")
    (root / "configs" / ".env.production").write_text("DB_PASSWORD=x\n")
    for name, body in {
        "docker": _DOCKER,
        "pg_dump": _PG_DUMP,
        "psql": _PSQL,
        "pg_isready": "#!/bin/sh\nexit 0\n",
    }.items():
        (bin_dir / name).write_text(body.replace("$STATE", str(state)))
        (bin_dir / name).chmod(0o755)
    (state / "dump").write_text(DUMP)
    (state / "pg_dump.rc").write_text("0")
    (state / "tables").write_text("0\n")
    backups = tmp_path / "backups"
    backups.mkdir()
    return Host(
        root=root,
        state=state,
        backups=backups,
        log=tmp_path / "backup.log",
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "BACKUP_DIR": str(backups)},
    )


def test_the_documented_cron_line_writes_a_dump_that_restores(host: Host) -> None:
    assert host.cron() == 0, host.log.read_text()

    (name,) = host.files()
    assert re.fullmatch(r"backup_\d{8}_\d{6}\.sql\.gz", name)
    # The names the container was created with, not hard-coded ones.
    assert (host.state / "pg_dump.args").read_text().split() == [
        "-U",
        "shopkeeper",
        "my-shop",
    ]

    result = host.restore(host.backups / name)
    assert result.returncode == 0, result.stderr
    assert "kept row" in (host.state / "restored").read_text()
    assert "-U shopkeeper -d my-shop" in (host.state / "psql.args").read_text()


@pytest.mark.parametrize("failure", ["pg_dump exits 1", "cut short", "no env file"])
def test_a_failed_backup_exits_nonzero_and_leaves_nothing(
    host: Host, failure: str
) -> None:
    (host.backups / "backup_20260101_020000.sql.gz").write_bytes(b"older, good")
    if failure == "pg_dump exits 1":
        (host.state / "pg_dump.rc").write_text("1")
    elif failure == "cut short":  # the pipe closed early, every exit status is 0
        (host.state / "dump").write_text(DUMP[:60])
    else:
        (host.root / "configs" / ".env.production").unlink()

    assert host.cron() != 0
    assert host.files() == ["backup_20260101_020000.sql.gz"]
    assert "created successfully" not in host.log.read_text()


def _dump_file(path: Path, text: str) -> Path:
    path.write_bytes(gzip.compress(text.encode()))
    return path


@pytest.mark.parametrize("mode", [(), ("--direct",)])
def test_a_database_with_tables_is_never_restored_over(
    host: Host, tmp_path: Path, mode: tuple[str, ...]
) -> None:
    (host.state / "tables").write_text("19\n")

    result = host.restore(_dump_file(tmp_path / "d.sql.gz", DUMP), *mode)

    assert result.returncode != 0
    assert "not empty (19 tables)" in result.stderr
    assert not (host.state / "restored").exists()


def test_an_incomplete_dump_is_refused_before_anything_is_written(
    host: Host, tmp_path: Path
) -> None:
    """psql commits whatever it received when its input ends early."""
    whole = gzip.compress((DUMP * 200).encode())
    (tmp_path / "gzip.sql.gz").write_bytes(whole[: len(whole) // 2])
    _dump_file(tmp_path / "dump.sql.gz", DUMP[:60])
    (tmp_path / "plain.sql").write_text(DUMP[:60])
    (tmp_path / "empty.sql").write_text("")

    for name in ("gzip.sql.gz", "dump.sql.gz", "plain.sql", "empty.sql"):
        result = host.restore(tmp_path / name)
        assert result.returncode != 0, name
        assert "nothing was restored" in result.stderr, name
    assert not (host.state / "restored").exists()


def test_plain_sql_that_pg_dump_did_not_write_still_restores(
    host: Host, tmp_path: Path
) -> None:
    (tmp_path / "hand.sql").write_text("CREATE TABLE mine (v int);\n")

    assert host.restore(tmp_path / "hand.sql").returncode == 0
    assert "mine" in (host.state / "restored").read_text()


def test_a_missing_variable_stops_the_restore_at_once(
    host: Host, tmp_path: Path
) -> None:
    (host.root / "configs" / ".env.production").write_text("")

    result = host.restore(_dump_file(tmp_path / "d.sql.gz", DUMP))

    assert result.returncode != 0
    assert "DB_PASSWORD" in result.stderr
