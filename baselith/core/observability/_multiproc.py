"""Housekeeping for Prometheus multiprocess mode (``PROMETHEUS_MULTIPROC_DIR``).

With several uvicorn workers every process writes its metrics to memory-mapped
files in one directory and ``/metrics`` aggregates them. That arrangement has
three failure modes of its own, all of them silent or sudden:

* the directory is missing, and the process dies at import with a bare
  ``FileNotFoundError`` from inside ``prometheus_client`` (reproduced by
  pointing the variable at ``/tmp/prometheus`` on a fresh container);
* the directory holds the files of a previous run, so counters resume from the
  last container's totals and every dead pid still reports its gauges;
* a worker that exits (recycled by ``UVICORN_LIMIT_MAX_REQUESTS``, or crashed
  and respawned by the supervisor) leaves its *live*-gauge files behind, so
  ``http_requests_in_progress`` keeps counting requests that ended with it.

Counter and histogram files of a dead worker are **kept**: they are the
worker's contribution to the running totals, and dropping them would make a
counter go backwards at every recycle. Only the live-gauge files are removed,
by ``prometheus_client``'s own ``mark_process_dead``.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path

__all__ = [
    "MULTIPROC_ENV",
    "clear_stale_multiprocess_files",
    "ensure_multiprocess_dir",
    "multiprocess_dir",
    "reap_dead_worker_gauges",
]

MULTIPROC_ENV = "PROMETHEUS_MULTIPROC_DIR"

#: ``gauge_livesum_1234.db`` — the per-worker file of a ``live*`` gauge. The
#: ``all``/``max``/``min``/``mostrecent`` modes are not matched on purpose:
#: those keep a dead worker's last value by design.
_LIVE_GAUGE_FILE = re.compile(r"^gauge_live[a-z]+_(\d+)\.db$")
#: Every gauge ``multiprocess_mode`` ``prometheus_client`` accepts; a test
#: compares the tuple with the installed library, so a new mode cannot go unseen.
_GAUGE_MODES = (
    "all",
    "liveall",
    "livemax",
    "livemin",
    "livemostrecent",
    "livesum",
    "max",
    "min",
    "mostrecent",
    "sum",
)
#: Exactly the names ``prometheus_client`` gives its per-process files
#: (``counter_12.db``, ``gauge_all_12.db``), capturing the pid. Nothing else is
#: ever deleted: the variable may point at a directory that also holds a SQLite
#: database or any other ``.db`` file of the operator's.
_METRIC_FILE = re.compile(
    rf"(?:counter|histogram|summary|gauge_(?:{'|'.join(_GAUGE_MODES)}))_(\d+)\.db"
)


def multiprocess_dir(environ: Mapping[str, str] | None = None) -> Path | None:
    """The configured multiprocess directory, or ``None`` when the mode is off."""
    raw = (os.environ if environ is None else environ).get(MULTIPROC_ENV, "").strip()
    return Path(raw) if raw else None


def ensure_multiprocess_dir(environ: Mapping[str, str] | None = None) -> Path | None:
    """Create the multiprocess directory when it is configured but absent.

    Must run before the first metric is created: ``prometheus_client`` opens
    its mmap file at that moment and raises if the directory is missing.

    Returns:
        The directory, or ``None`` when ``PROMETHEUS_MULTIPROC_DIR`` is unset.

    Raises:
        OSError: The directory cannot be created (read-only filesystem, no
            permission). Left to propagate: the alternative is the same crash,
            two frames deeper, with a worse message.
    """
    path = multiprocess_dir(environ)
    if path is not None:
        path.mkdir(parents=True, exist_ok=True)
    return path


def clear_stale_multiprocess_files(
    environ: Mapping[str, str] | None = None, *, pid: int | None = None
) -> int:
    """Delete the previous run's metric files — from the main process only.

    A worker calling this would wipe the files its siblings are writing, so it
    does nothing in a child process (``multiprocessing.parent_process()`` is set
    in every spawned uvicorn worker and reloader child). The calling process's
    own files are kept: with one worker the "main" process *is* the server and
    may already have created metrics.

    Only files named the way ``prometheus_client`` names them are removed; any
    other file in the directory, ``.db`` or not, is left alone.

    Args:
        environ: Environment to read (the process environment by default).
        pid: The pid whose files are live (this process by default).

    Returns:
        The number of files removed.
    """
    # Imported here: ``multiprocessing`` is not otherwise loaded by this
    # package, and a process that never clears the directory should not pay for it.
    import multiprocessing

    if multiprocessing.parent_process() is not None:
        return 0
    path = multiprocess_dir(environ)
    if path is None or not path.is_dir():
        return 0
    own = os.getpid() if pid is None else pid
    removed = 0
    for entry in path.glob("*.db"):
        match = _METRIC_FILE.fullmatch(entry.name)
        if match is None or int(match.group(1)) == own:
            continue
        entry.unlink(missing_ok=True)
        removed += 1
    return removed


def _pid_exists(pid: int) -> bool:
    """Whether *pid* is a running process (signal 0 only checks existence)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


def reap_dead_worker_gauges(
    environ: Mapping[str, str] | None = None,
    *,
    pid: int | None = None,
    exists: Callable[[int], bool] = _pid_exists,
) -> list[int]:
    """Drop the live-gauge files of workers that no longer run.

    Called when a worker starts: a recycled or crashed worker's replacement is
    started right after the old one exited, so this is the moment its leftovers
    can be told from a sibling's. A pid the kernel has reused for an unrelated
    process is not detected until the next call — the cost is a stale gauge for
    one more worker generation, never a removed live one.

    Args:
        environ: Environment to read (the process environment by default).
        pid: The pid that must never be reaped (this process by default).
        exists: Liveness test, injectable for tests.

    Returns:
        The pids whose gauge files were removed.
    """
    path = multiprocess_dir(environ)
    if path is None or not path.is_dir():
        return []
    own = os.getpid() if pid is None else pid
    dead = sorted(
        {
            int(match.group(1))
            for entry in path.iterdir()
            if (match := _LIVE_GAUGE_FILE.match(entry.name)) is not None
        }
        - {own}
    )
    dead = [candidate for candidate in dead if not exists(candidate)]
    if dead:
        from prometheus_client import multiprocess

        for candidate in dead:
            multiprocess.mark_process_dead(  # type: ignore[no-untyped-call]
                candidate, str(path)
            )
    return dead
