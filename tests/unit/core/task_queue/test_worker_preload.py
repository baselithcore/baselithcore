"""The worker imports what jobs need before it forks a child for one."""

from __future__ import annotations

import gc
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from baselith.core.bootstrap import worker as bootstrap
from baselith.core.task_queue import jobs, worker

REPO_ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture(autouse=True)
def _unfreeze():
    yield
    gc.unfreeze()


def test_every_listed_module_loads():
    assert jobs.preload() == len(jobs._JOB_IMPORTS)
    assert gc.get_freeze_count() > 0


def test_a_module_that_fails_to_import_does_not_stop_the_worker(monkeypatch):
    monkeypatch.setattr(
        jobs, "_JOB_IMPORTS", ("baselith.core.task_queue.status", "no.such.module")
    )
    assert jobs.preload() == 1


def test_the_list_covers_what_a_job_imports_on_first_use():
    """A forked child that still has to import something pays for it per job."""
    probe = (
        "import sys\n"
        "from baselith.core.task_queue import jobs\n"
        "jobs.preload()\n"
        "before = set(sys.modules)\n"
        "from baselith.core.task_queue.jobs import agent_run, documents, indexing\n"
        "from baselith.core.task_queue.status import TaskStatus, get_task_tracker\n"
        "from baselith.core.webhooks.service import get_webhook_service\n"
        "from baselith.core.chat import chat_service\n"
        "from baselith.core.models.chat import ChatRequest\n"
        "from baselith.core.services.user_memory.background import drain_learning\n"
        "print(len(set(sys.modules) - before))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=110,
        check=True,
    )
    assert result.stdout.strip().splitlines()[-1] == "0"


@pytest.mark.parametrize("entry_point", ["start_worker", "run_worker"])
def test_the_worker_is_prepared_before_it_takes_a_job(monkeypatch, entry_point):
    steps = []
    built = MagicMock()
    built.work.side_effect = lambda **_: steps.append("work")
    monkeypatch.setattr(bootstrap, "prepare_worker", lambda: steps.append("prepare"))
    monkeypatch.setattr(worker, "build_worker", lambda *_: built)
    monkeypatch.setattr(worker, "_connect", lambda _: MagicMock())
    monkeypatch.setattr(worker.signal, "signal", MagicMock())
    monkeypatch.setattr(worker.os, "setpgrp", MagicMock())
    if entry_point == "start_worker":
        worker.start_worker(["default"])
    else:
        worker.run_worker("redis://127.0.0.1:9/0", ["default"])
    assert steps == ["prepare", "work"]


def test_a_refused_start_starts_no_child(monkeypatch):
    """Refused only in the children, the supervisor would restart them for ever."""

    def refuse():
        raise RuntimeError("no audit key")

    supervisor = MagicMock()
    monkeypatch.setattr(bootstrap, "check_worker_start", refuse)
    monkeypatch.setattr(worker, "WorkerSupervisor", supervisor)
    with pytest.raises(RuntimeError, match="no audit key"):
        worker.start_worker(["default"], concurrency=2)
    supervisor.assert_not_called()
