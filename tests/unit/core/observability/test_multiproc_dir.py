"""Prometheus multiprocess housekeeping: a missing directory, a previous run's
files, and the gauges a recycled worker leaves behind."""

from __future__ import annotations

import multiprocessing
import subprocess
import sys
from pathlib import Path

import pytest

from baselith.core.observability import _multiproc as mp

REPO_ROOT = Path(__file__).resolve().parents[4]


def _env(path: Path) -> dict[str, str]:
    return {mp.MULTIPROC_ENV: str(path)}


def _touch(directory: Path, *names: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).write_bytes(b"x")


def _names(directory: Path) -> set[str]:
    return {p.name for p in directory.iterdir()}


# -- the directory ----------------------------------------------------------


def test_a_missing_directory_is_created(tmp_path: Path) -> None:
    target = tmp_path / "a" / "prometheus"

    assert mp.ensure_multiprocess_dir(_env(target)) == target
    assert target.is_dir()
    assert mp.ensure_multiprocess_dir(_env(target)) == target  # idempotent


def test_unset_means_the_mode_is_off() -> None:
    assert mp.ensure_multiprocess_dir({}) is None
    assert mp.multiprocess_dir({mp.MULTIPROC_ENV: "  "}) is None


def test_importing_the_metrics_module_survives_a_missing_directory(
    tmp_path: Path,
) -> None:
    """The reproduced crash: ``FileNotFoundError`` from inside prometheus_client."""
    target = tmp_path / "does" / "not" / "exist"
    probe = "import baselith.core.observability.metrics\nprint('imported')"
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env={**_base_env(), mp.MULTIPROC_ENV: str(target)},
        timeout=110,
    )

    assert result.returncode == 0, result.stderr[-1500:]
    assert target.is_dir()


def _base_env() -> dict[str, str]:
    import os

    return {k: v for k, v in os.environ.items() if k != mp.MULTIPROC_ENV}


# -- the previous run's files ----------------------------------------------


def test_clear_removes_stale_files_but_keeps_this_process(
    tmp_path: Path,
) -> None:
    _touch(
        tmp_path,
        "counter_11.db",
        "histogram_12.db",
        "gauge_livesum_11.db",
        "counter_999.db",  # this process
        "gauge_all_999.db",
        "README",
    )

    removed = mp.clear_stale_multiprocess_files(_env(tmp_path), pid=999)

    assert removed == 3
    assert _names(tmp_path) == {"counter_999.db", "gauge_all_999.db", "README"}


def test_clear_does_nothing_in_a_child_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker clearing the directory would erase its siblings' metrics."""
    _touch(tmp_path, "counter_11.db")
    monkeypatch.setattr(multiprocessing, "parent_process", lambda: object())

    assert mp.clear_stale_multiprocess_files(_env(tmp_path), pid=999) == 0
    assert _names(tmp_path) == {"counter_11.db"}


def test_clear_with_the_mode_off_or_no_directory_is_a_no_op(tmp_path: Path) -> None:
    assert mp.clear_stale_multiprocess_files({}) == 0
    assert mp.clear_stale_multiprocess_files(_env(tmp_path / "absent")) == 0


# -- a recycled worker's gauges ---------------------------------------------


def test_reap_drops_only_the_live_gauges_of_dead_workers(tmp_path: Path) -> None:
    _touch(
        tmp_path,
        "gauge_livesum_100.db",  # dead worker: drop
        "gauge_livemax_100.db",  # dead worker: drop
        "gauge_livesum_200.db",  # live sibling: keep
        "gauge_livesum_999.db",  # this process: keep
        "counter_100.db",  # a dead worker's totals: keep
        "histogram_100.db",
        "gauge_all_100.db",  # 'all' mode keeps the last value by design
        "gauge_mostrecent_100.db",
    )

    reaped = mp.reap_dead_worker_gauges(
        _env(tmp_path), pid=999, exists=lambda p: p == 200
    )

    assert reaped == [100]
    assert _names(tmp_path) == {
        "gauge_livesum_200.db",
        "gauge_livesum_999.db",
        "counter_100.db",
        "histogram_100.db",
        "gauge_all_100.db",
        "gauge_mostrecent_100.db",
    }


def test_reap_never_touches_its_own_files_even_if_liveness_lies(
    tmp_path: Path,
) -> None:
    _touch(tmp_path, "gauge_livesum_999.db")

    assert (
        mp.reap_dead_worker_gauges(_env(tmp_path), pid=999, exists=lambda _p: False)
        == []
    )
    assert _names(tmp_path) == {"gauge_livesum_999.db"}


def test_reap_with_the_mode_off_is_a_no_op() -> None:
    assert mp.reap_dead_worker_gauges({}) == []


def test_pid_exists_tells_this_process_from_a_gone_one() -> None:
    import os

    assert mp._pid_exists(os.getpid())
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    assert not mp._pid_exists(proc.pid)


# -- the in-flight gauge ------------------------------------------------------


def test_the_in_flight_gauge_sums_live_workers_without_a_pid_label(
    tmp_path: Path,
) -> None:
    """``livesum``: one series per method, dead workers dropped on reap — not
    one ``pid``-labelled series per worker that ever existed."""
    probe = (
        "from baselith.core.observability import metrics\n"
        "from prometheus_client import CollectorRegistry, multiprocess\n"
        "metrics.HTTP_REQUESTS_IN_PROGRESS.labels('GET').inc(3)\n"
        "registry = CollectorRegistry()\n"
        "multiprocess.MultiProcessCollector(registry)\n"
        "samples = [s for f in registry.collect() "
        "for s in f.samples if s.name == 'http_requests_in_progress']\n"
        "print(sorted((tuple(sorted(s.labels.items())), s.value) for s in samples))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env={**_base_env(), mp.MULTIPROC_ENV: str(tmp_path)},
        timeout=110,
        check=True,
    )

    assert result.stdout.strip().splitlines()[-1] == "[((('method', 'GET'),), 3.0)]"


def test_a_starting_worker_reaps_its_predecessors_gauges() -> None:
    """The lifespan is where a recycled worker's replacement notices."""
    import inspect

    from baselith.core.api import lifespan

    source = inspect.getsource(lifespan.lifespan)
    assert "reap_dead_worker_gauges()" in source
