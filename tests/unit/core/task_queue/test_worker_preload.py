"""The worker imports what jobs need before it forks a child for one."""

from __future__ import annotations

import gc
import subprocess
import sys
from pathlib import Path

import pytest

from baselith.core.task_queue import jobs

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


def test_both_worker_entry_points_preload():
    source = (REPO_ROOT / "baselith/core/task_queue/worker.py").read_text()
    assert source.count('import_module("baselith.core.task_queue.jobs").preload()') == 2
