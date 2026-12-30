"""``schema-init`` ends once its report is printed, whatever the plugins left open.

On a Docker Compose host the command printed its JSON and never returned: the
pools the plugins had opened kept retrying, ``asyncio.run`` waited for the
executor and the interpreter joined a thread at exit. A deploy step that never
returns blocks the deploy (and the one-click core updater times it out as a
failed migration). These tests pin each bound of the teardown.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from baselith.core.cli.commands.plugin import _schema_teardown as td

# The package re-exports the ``schema_init`` function under the module's name.
si = importlib.import_module("baselith.core.cli.commands.plugin.schema_init")

pytestmark = pytest.mark.unit


class _AsyncPool:
    """Stands in for psycopg_pool's async pool (the real one is mocked in tests)."""

    def __init__(self, *, hangs: bool = False) -> None:
        self.closed = False
        self._hangs = hangs

    async def close(self, timeout: float = 5.0) -> None:
        if self._hangs:
            await asyncio.sleep(3600)
        self.closed = True


class _SyncPool:
    def __init__(self) -> None:
        self.closed = False
        self.thread: str | None = None

    def close(self, timeout: float = 5.0) -> None:
        self.thread = threading.current_thread().name
        self.closed = True


@pytest.fixture
def pool_types() -> tuple[type[_AsyncPool], type[_SyncPool]]:
    """Pool classes of this test alone.

    The teardown finds pools by type across the whole process, so with shared
    classes a pool another test left open would be counted here too.
    """
    return type("AsyncPool", (_AsyncPool,), {}), type("SyncPool", (_SyncPool,), {})


async def test_close_open_pools_closes_plugin_pools_of_both_kinds(
    pool_types: tuple[type[_AsyncPool], type[_SyncPool]],
) -> None:
    async_pool, sync_pool = pool_types
    a, s, done = async_pool(), sync_pool(), async_pool()
    done.closed = True
    n = await td.close_open_pools(1, async_type=async_pool, sync_type=sync_pool)
    assert n == 2 and a.closed and s.closed
    assert s.thread != threading.current_thread().name  # never on the loop


async def test_a_pool_that_will_not_close_does_not_hold_the_run(
    pool_types: tuple[type[_AsyncPool], type[_SyncPool]],
) -> None:
    async_pool, sync_pool = pool_types
    stuck, fine = async_pool(hangs=True), async_pool()
    # The stuck pool holds for an hour. The bound is generous because it also
    # covers two walks over every object of the test process, which take seconds
    # on a loaded CI runner.
    async with asyncio.timeout(30):
        await td.close_open_pools(0.1, async_type=async_pool, sync_type=sync_pool)
    assert fine.closed and not stuck.closed


def test_run_bounded_closes_what_the_run_left_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[int] = []

    async def fake_close() -> int:
        seen.append(1)
        return 0

    monkeypatch.setattr(td, "close_open_pools", fake_close)

    async def main() -> int:
        return 0

    assert td.run_bounded(main()) == 0
    assert seen == [1]


def test_leftover_tasks_are_cancelled_and_the_code_returned() -> None:
    seen: list[asyncio.Task[Any]] = []

    async def main() -> int:
        seen.append(asyncio.get_running_loop().create_task(asyncio.sleep(3600)))
        return 4

    assert td.run_bounded(main()) == 4
    assert seen[0].cancelled()


def test_a_stuck_executor_thread_is_not_waited_for_minutes() -> None:
    release = threading.Event()

    async def main() -> int:
        asyncio.get_running_loop().run_in_executor(None, release.wait, 60)
        return 0

    started = time.monotonic()
    try:
        assert td.run_bounded(main(), grace=0.2) == 0
        # The thread waits 60 s, and asyncio.run would wait for it. Generous for
        # the reason given above: the teardown walks every object first.
        assert time.monotonic() - started < 30
    finally:
        release.set()
        _drain()


def _drain() -> None:
    """Let the released executor threads end before the next test counts threads."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and any(
        t.name.startswith("asyncio_") for t in threading.enumerate()
    ):
        time.sleep(0.05)


_CHILD = """
import sys, threading
from baselith.core.cli.commands.plugin._schema_teardown import exit_if_stuck
if sys.argv[1] == "stray":
    threading.Thread(target=threading.Event().wait, name="stuck-retry").start()
exit_if_stuck(2)
print("returned normally", flush=True)
sys.exit(0)
"""


def _child(mode: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _CHILD, mode],
        # the tree under test, not whatever copy the interpreter has installed
        env={**os.environ, "PYTHONPATH": str(Path(td.__file__).resolve().parents[5])},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_no_stray_thread_means_a_normal_return() -> None:
    done = _child("clean")
    assert (done.returncode, done.stdout.strip()) == (0, "returned normally")


def test_a_stray_thread_ends_the_process_with_the_runs_code() -> None:
    done = _child("stray")  # without the hard exit this child never ends
    assert done.returncode == 2
    assert "returned normally" not in done.stdout
    assert "stuck-retry" in done.stderr


def test_daemon_threads_do_not_count() -> None:
    release = threading.Event()
    daemon = threading.Thread(target=release.wait, daemon=True)
    daemon.start()
    try:
        assert daemon not in td.stuck_threads()
    finally:
        release.set()


def test_schema_init_runs_bounded_and_checks_for_strays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_run(name: str | None, *, json_output: bool) -> int:
        return 3

    checked: list[int] = []
    monkeypatch.setattr(si, "_run", fake_run)
    monkeypatch.setattr(td, "exit_if_stuck", checked.append)
    assert si.schema_init(None, json_output=True) == 3
    assert checked == [3]
