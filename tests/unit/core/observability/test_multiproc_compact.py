"""The metric files of finished jobs are folded, and no count changes.

In subprocesses: ``prometheus_client`` picks its multiprocess values when it is first
imported, and each job here is a real fork.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from baselith.core.observability import _multiproc_compact as compact

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(not hasattr(os, "fork"), reason="a worker needs fork"),
]

REPO_ROOT = Path(__file__).resolve().parents[4]

PRELUDE = """
import os, signal, sys, threading, time
from pathlib import Path
from prometheus_client import Counter, Gauge, Histogram
from baselith.core.observability._multiproc_compact import (
    compact_dead_processes, compact_finished_jobs, read_worker_metrics,
)
DIR = Path(os.environ["PROMETHEUS_MULTIPROC_DIR"])
JOBS = Counter("jobs", "d", ["kind"])
TOOK = Histogram("took", "d", buckets=(1, 5))
# With a label: one without writes a 0 of its own in every process that imports it.
GAUGES = {
    mode: Gauge(f"g_{mode}", "d", ["kind"], multiprocess_mode=mode)
    for mode in ("sum", "max", "min", "mostrecent", "livesum", "liveall")
}

def start(work):
    pid = os.fork()
    if not pid:
        try:
            work()
        finally:
            os._exit(0)
    return pid

def run(work):
    os.waitpid(start(work), 0)

def read():
    return {
        s.name + (s.labels.get("le") and "|" + s.labels["le"] or ""): s.value
        for m in read_worker_metrics(DIR) for s in m.samples
    }

def files():
    # Without those of this process, the worker of the test.
    own = f"_{os.getpid()}.db"
    return sorted(p.name for p in DIR.glob("*.db") if not p.name.endswith(own))
"""


def _run(directory: Path, script: str) -> str:
    done = subprocess.run(
        [sys.executable, "-c", PRELUDE + textwrap.dedent(script)],
        capture_output=True,
        text=True,
        timeout=90,
        cwd=REPO_ROOT,
        env={
            **os.environ,
            "PROMETHEUS_MULTIPROC_DIR": str(directory),
            "PYTHONPATH": str(REPO_ROOT),
        },
    )
    assert done.returncode == 0, done.stderr[-3000:]
    return done.stdout


def test_the_files_do_not_grow_with_the_jobs_and_every_count_stays(
    tmp_path: Path,
) -> None:
    _run(
        tmp_path,
        """
        def job():
            JOBS.labels("a").inc()
            TOOK.observe(3)

        seen = []
        for _ in range(3):
            for _ in range(5):
                run(job)
                compact_finished_jobs()
            seen.append(files())
        assert seen[0] == seen[1] == seen[2], seen
        total = read()
        assert total["jobs_total"] == 15, total
        assert total["took_count"] == 15 and total["took_sum"] == 45, total
        assert total["took_bucket|1.0"] == 0 and total["took_bucket|5.0"] == 15, total
        """,
    )


def test_each_kind_of_gauge_keeps_its_meaning(tmp_path: Path) -> None:
    """Folded or not, a scrape reads the same; a live gauge ends with its process."""
    _run(
        tmp_path,
        """
        for value in (4, 9, 2):
            def job():
                for gauge in GAUGES.values():
                    gauge.labels("a").set(value)
            run(job)
        before = read()
        assert compact_dead_processes() > 0
        after = read()
        assert (after["g_sum"], after["g_max"], after["g_min"]) == (15, 9, 2), after
        assert after["g_mostrecent"] == 2, after
        for name in ("g_sum", "g_max", "g_min", "g_mostrecent"):
            assert after[name] == before[name], name
        assert "g_livesum" not in after and "g_liveall" not in after, after
        assert not [name for name in files() if "live" in name], files()

        # And again, over an archive that is already there.
        def higher():
            GAUGES["max"].labels("a").set(20)
            GAUGES["min"].labels("a").set(7)
        run(higher)
        compact_dead_processes()
        assert (read()["g_max"], read()["g_min"]) == (20, 2)
        """,
    )


def test_a_killed_job_keeps_what_it_had_counted(tmp_path: Path) -> None:
    _run(
        tmp_path,
        """
        def job():
            JOBS.labels("a").inc(3)
            os.kill(os.getpid(), signal.SIGKILL)
        run(job)
        compact_finished_jobs()
        assert read()["jobs_total"] == 3
        """,
    )


def test_jobs_that_run_while_others_are_folded_lose_nothing(tmp_path: Path) -> None:
    """Two workers fold and a reader scrapes, all while jobs are counting."""
    _run(
        tmp_path,
        """
        def worker():
            def job():
                for _ in range(20):
                    JOBS.labels("a").inc()
            for _ in range(25):
                running = [start(job), start(job)]
                compact_finished_jobs()
                for pid in running:
                    os.waitpid(pid, 0)
                    compact_finished_jobs()

        workers = [start(worker), start(worker)]
        last, scrapes = 0, 0
        while workers:
            now = read().get("jobs_total", 0)
            assert now >= last, (last, now)
            last, scrapes = now, scrapes + 1
            workers = [p for p in workers if os.waitpid(p, os.WNOHANG) == (0, 0)]
        compact_dead_processes()
        assert read()["jobs_total"] == 2 * 25 * 2 * 20, read()
        assert scrapes > 5
        assert all(name.endswith("_0.db") for name in files()), files()
        """,
    )


def test_a_file_that_was_never_filled_does_not_stop_the_rest(tmp_path: Path) -> None:
    """A process killed between creating its file and sizing it."""
    _run(
        tmp_path,
        """
        run(lambda: JOBS.labels("a").inc())
        (DIR / "counter_999999.db").touch()
        assert read()["jobs_total"] == 1
        compact_dead_processes(exists=lambda pid: False)
        assert all(name.endswith("_0.db") for name in files()), files()
        assert read()["jobs_total"] == 1
        """,
    )


def test_a_running_process_keeps_its_file(tmp_path: Path) -> None:
    (tmp_path / "counter_41.db").write_bytes(b"not read")

    removed = compact.compact_dead_processes(
        {"PROMETHEUS_MULTIPROC_DIR": str(tmp_path)}, exists=lambda pid: pid == 41
    )

    assert removed == 0
    assert (tmp_path / "counter_41.db").exists()


def test_a_failure_to_fold_is_logged_and_does_not_reach_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logged: list[str] = []

    def broken() -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(compact, "compact_dead_processes", broken)
    monkeypatch.setattr(
        compact.logger, "warning", lambda event, **_: logged.append(event)
    )

    compact.compact_finished_jobs()

    assert logged == ["worker_metrics_not_compacted"]


def test_without_multiprocess_mode_there_is_nothing_to_do() -> None:
    assert compact.compact_dead_processes({}) == 0
