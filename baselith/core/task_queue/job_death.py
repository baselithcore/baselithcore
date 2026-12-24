"""Why the process running a job died, in words an operator can act on.

A job that raises brings its own traceback. A job whose process was killed
brings only the status the operating system reports to the worker, and leaves
undone whatever it does at its end: :func:`settle_dead_job` queues that.
"""

from __future__ import annotations

import os
import signal
from typing import Any

from rq import Retry
from rq.exceptions import AbandonedJobError

#: Job function -> the job that finishes its bookkeeping after a sudden death. In
#: code, not in the job's metadata, so nothing stored in Redis names code to run.
_SETTLED_BY = {
    "baselith.core.task_queue.jobs.agent_run.run_agent_task": (
        "baselith.core.task_queue.jobs.agent_run_death.settle_dead_agent_run"
    ),
}
_KEPT_META = ("tenant_id", "principal")


class JobKilledError(Exception):
    """The process running a job died, so the job had no chance to raise."""


def _signal_name(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:  # a real-time signal has no name
        return f"signal {number}"


def job_killed_error(wait_status: int | None) -> JobKilledError:
    """Describe the end of a job's process.

    Args:
        wait_status: Status from ``os.wait4``, or ``None`` when the worker has
            none: it stopped the job itself, or something else reaped it.
    """
    if wait_status is None:
        reason = "ended without a result, or was stopped past the job's time limit"
    elif os.WIFSIGNALED(wait_status):
        number = os.WTERMSIG(wait_status)
        reason = f"was killed by {_signal_name(number)}"
        if number == signal.SIGKILL:
            reason += " (often out of memory)"
    else:
        reason = f"exited with code {os.WEXITSTATUS(wait_status)}"
    return JobKilledError(f"The process running the job {reason}")


def settle_dead_job(job: Any, exc: BaseException) -> None:
    """Queue what ``job`` could not do because it was killed. No-op if it raised."""
    if not isinstance(exc, JobKilledError | AbandonedJobError):
        return
    settler = _SETTLED_BY.get(job.func_name)
    if settler is None:
        return
    from baselith.core.task_queue import get_queue

    meta = job.meta or {}
    get_queue(job.origin).enqueue(
        settler,
        job.id,
        str(exc) or "The worker running the job died",
        meta={key: meta[key] for key in _KEPT_META if key in meta},
        retry=Retry(max=3, interval=[10, 60, 300]),
    )


__all__ = ["JobKilledError", "job_killed_error", "settle_dead_job"]
