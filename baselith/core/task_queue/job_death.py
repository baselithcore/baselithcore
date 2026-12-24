"""Why the process running a job died, in words an operator can act on.

A job that raises brings its own traceback. A job whose process was killed
brings only the status the operating system reports to the worker.
"""

from __future__ import annotations

import os
import signal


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


__all__ = ["JobKilledError", "job_killed_error"]
