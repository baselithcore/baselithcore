"""Folding the metric files of finished processes into one set.

A queue worker runs every job in a process of its own, and in multiprocess mode
(``PROMETHEUS_MULTIPROC_DIR``) each of those leaves files behind. They hold counts
that must stay in the totals, and there is a new set after every job. So the worker
folds them, when a job ends, into files of its own (``counter_0.db``: no process has
the pid 0), and the directory keeps the size of the processes that are running.

A reader must never see a count twice, or not at all, while that happens: folding
holds the lock of the directory alone, reading (:func:`read_worker_metrics`) shares
it. The jobs themselves take no lock. Only files of processes that no longer exist
are touched, and a killed process leaves its counts in the file like any other.
"""

from __future__ import annotations

import os
import struct
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from baselith.core.observability._multiproc import (
    _METRIC_FILE,
    _pid_exists,
    multiprocess_dir,
)
from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from prometheus_client.metrics_core import Metric

logger = get_logger(__name__)

__all__ = [
    "compact_dead_processes",
    "compact_finished_jobs",
    "read_worker_metrics",
]

#: The pid in the names of the folded files. It never belongs to a process that
#: writes metrics, and ``prometheus_client`` reads the files like any other.
_ARCHIVE_PID = 0
_LOCK_FILE = ".compact.lock"

_Entry = tuple[float, float]  # value, timestamp


@contextmanager
def _locked(path: Path, *, shared: bool) -> Iterator[None]:
    """Hold the directory's lock; the kernel drops it if the process dies."""
    import fcntl

    handle = os.open(path / _LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def _newest(old: _Entry, new: _Entry) -> _Entry:
    return new if new[1] >= old[1] else old


#: How two processes' values of one series become one, by file prefix. What is not
#: here (``gauge_all``, one series per pid) keeps the last process's value.
_COMBINE: dict[str, Callable[[_Entry, _Entry], _Entry]] = {
    **dict.fromkeys(
        ("counter", "histogram", "summary", "gauge_sum"),
        lambda old, new: (old[0] + new[0], 0.0),
    ),
    "gauge_max": lambda old, new: max(old, new),
    "gauge_min": lambda old, new: min(old, new),
    "gauge_mostrecent": _newest,
}


def _entries(path: Path) -> Iterator[tuple[str, _Entry]]:
    """The series in one file; none when its process died while creating it."""
    from prometheus_client.mmap_dict import MmapedDict

    if path.stat().st_size == 0:
        return
    for key, value, timestamp, _ in MmapedDict.read_all_values_from_file(  # type: ignore[no-untyped-call]
        str(path)
    ):
        yield key, (value, timestamp)


def _fold(prefix: str, dead: list[Path], path: Path) -> None:
    """Add the files of one kind to their archive, then delete them."""
    from prometheus_client.mmap_dict import MmapedDict

    archive = path / f"{prefix}_{_ARCHIVE_PID}.db"
    combine = _COMBINE.get(prefix, lambda _old, new: new)
    totals: dict[str, _Entry] = {}
    for source in [archive, *dead] if archive.exists() else dead:
        for key, entry in _entries(source):
            totals[key] = combine(totals[key], entry) if key in totals else entry
    # Written aside and moved into place: a worker killed while it writes leaves the
    # old archive and the files it was adding, not half a sum.
    scratch = archive.with_suffix(".tmp")
    scratch.unlink(missing_ok=True)
    fresh = MmapedDict(str(scratch))  # type: ignore[no-untyped-call]
    try:
        for key, (value, timestamp) in totals.items():
            fresh.write_value(key, value, timestamp)  # type: ignore[no-untyped-call]
    finally:
        fresh.close()  # type: ignore[no-untyped-call]
    os.replace(scratch, archive)
    for source in dead:
        source.unlink()


def compact_dead_processes(
    environ: Mapping[str, str] | None = None,
    *,
    exists: Callable[[int], bool] = _pid_exists,
) -> int:
    """Fold the files of processes that no longer run; drop their live gauges.

    Args:
        environ: Environment to read (the process environment by default).
        exists: Liveness test, injectable for tests. A process that has ended and
            was not waited for yet still exists, and is left for the next call.

    Returns:
        The number of files removed.
    """
    path = multiprocess_dir(environ)
    if path is None or not path.is_dir():
        return 0
    with _locked(path, shared=False):
        dead: dict[str, list[Path]] = {}
        alive: dict[int, bool] = {_ARCHIVE_PID: True, os.getpid(): True}
        for entry in path.glob("*.db"):
            match = _METRIC_FILE.fullmatch(entry.name)
            if match is None:
                continue
            pid = int(match.group(1))
            if pid not in alive:
                alive[pid] = exists(pid)
            if not alive[pid]:
                dead.setdefault(entry.name.rpartition("_")[0], []).append(entry)
        for prefix, files in dead.items():
            if prefix.startswith("gauge_live"):
                for entry in files:
                    entry.unlink()
                continue
            _fold(prefix, sorted(files, key=lambda f: f.stat().st_mtime), path)
    return sum(len(files) for files in dead.values())


def compact_finished_jobs() -> None:
    """:func:`compact_dead_processes` for the worker's loop: never raises.

    What could not be folded is still counted where it is, and the next job tries
    again.
    """
    try:
        compact_dead_processes()
    except (OSError, ValueError, RuntimeError, struct.error) as exc:
        logger.warning("worker_metrics_not_compacted", error=repr(exc))


def read_worker_metrics(path: Path) -> Iterable[Metric]:
    """The metrics of every process that wrote, or writes, to ``path``."""
    from prometheus_client.multiprocess import MultiProcessCollector

    with _locked(path, shared=True):
        # A process creates its file and then sizes it: in between it is empty, and
        # the library cannot read that.
        files = [str(f) for f in path.glob("*.db") if f.stat().st_size]
        merged: Any = MultiProcessCollector.merge(files)  # type: ignore[no-untyped-call]
        return list(merged)
