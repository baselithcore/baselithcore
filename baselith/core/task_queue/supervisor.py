"""Several worker processes under one parent that restarts and stops them."""

from __future__ import annotations

import os
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass
from types import FrameType
from typing import Any, Protocol

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = ["DEFAULT_STOP_TIMEOUT_S", "ChildProcess", "WorkerSupervisor"]

#: Seconds the supervisor waits for children to finish the job in flight
#: after a stop signal: inside the chart's 120s worker grace, with room left
#: for the terminate/kill escalation.
DEFAULT_STOP_TIMEOUT_S = 100.0
_RESTART_BACKOFF_INITIAL_S = 1.0
_RESTART_BACKOFF_MAX_S = 60.0
#: A child that ran at least this long before dying is restarted at once.
_STABLE_RUN_S = 60.0
_TERMINATE_GRACE_S = 5.0


class ChildProcess(Protocol):
    """The slice of :class:`multiprocessing.Process` the supervisor uses."""

    @property
    def pid(self) -> int | None: ...

    @property
    def exitcode(self) -> int | None: ...

    def start(self) -> None: ...

    def is_alive(self) -> bool: ...

    def join(self, timeout: float | None = None) -> None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...


@dataclass
class _Slot:
    process: ChildProcess | None = None
    started_at: float = 0.0
    failures: int = 0
    next_start_at: float = 0.0


class WorkerSupervisor:
    """Keep ``count`` worker processes alive and stop them on a signal.

    The orchestrator signals PID 1 only, so the supervisor forwards SIGTERM
    and SIGINT to every child (each runs RQ's own warm/cold shutdown). A
    child that exits while the supervisor is not stopping is restarted, with
    exponential backoff per slot so a crash loop cannot spin. On stop it
    joins the children for at most ``stop_timeout`` seconds, then terminates
    and finally kills what is left, so the process always exits.
    """

    def __init__(
        self,
        spawn: Callable[[], ChildProcess],
        count: int,
        *,
        stop_timeout: float = DEFAULT_STOP_TIMEOUT_S,
        poll_interval: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._spawn = spawn
        self._slots = [_Slot() for _ in range(max(1, count))]
        self._stop_timeout = stop_timeout
        self._poll_interval = poll_interval
        self._clock = clock
        self._sleep = sleep
        self._stopping = False
        self._stop_signum: int = signal.SIGTERM
        self._pid = os.getpid()

    @property
    def stopping(self) -> bool:
        """Whether a stop has been requested."""
        return self._stopping

    def children(self) -> list[ChildProcess]:
        """The child processes currently owned by a slot."""
        return [slot.process for slot in self._slots if slot.process is not None]

    def request_stop(self, signum: int = signal.SIGTERM) -> None:
        """Stop supervising and forward ``signum`` to every live child.

        Safe from a signal handler. A second call forwards again, which RQ
        turns into a cold shutdown (the job in flight is killed).
        """
        if os.getpid() != self._pid:  # inherited copy in a forked child
            return
        self._stopping = True
        self._stop_signum = signum
        for child in self.children():
            self._signal_child(child, signum)

    @staticmethod
    def _signal_child(child: ChildProcess, signum: int) -> None:
        pid = child.pid
        if pid is None or not child.is_alive():
            return
        try:
            os.kill(pid, signum)
        except ProcessLookupError:
            return

    def supervise_once(self) -> None:
        """Reap dead children and start the ones whose backoff has elapsed."""
        now = self._clock()
        for index, slot in enumerate(self._slots):
            child = slot.process
            if child is not None and not child.is_alive():
                child.join(0)
                lived = now - slot.started_at
                slot.failures = 0 if lived >= _STABLE_RUN_S else slot.failures + 1
                delay = (
                    0.0
                    if slot.failures == 0
                    else min(
                        _RESTART_BACKOFF_INITIAL_S * 2 ** (slot.failures - 1),
                        _RESTART_BACKOFF_MAX_S,
                    )
                )
                slot.process = None
                slot.next_start_at = now + delay
                if not self._stopping:
                    logger.warning(
                        "rq_worker_child_exited slot=%d exitcode=%s restart_in_s=%.1f",
                        index,
                        child.exitcode,
                        delay,
                    )
            if (
                slot.process is None
                and not self._stopping
                and now >= slot.next_start_at
            ):
                process = self._spawn()
                process.start()
                slot.process = process
                slot.started_at = now
                if self._stopping:
                    # A stop landed between start() and the slot assignment,
                    # so request_stop() could not see this child; it is in
                    # its own process group and would never hear of it.
                    self._signal_child(process, self._stop_signum)

    def shutdown(self) -> None:
        """Join the children within ``stop_timeout``; terminate, then kill."""
        deadline = self._clock() + self._stop_timeout
        for child in self.children():
            child.join(max(0.0, deadline - self._clock()))
        for child in self.children():
            if child.is_alive():
                logger.warning("rq_worker_child_terminate pid=%s", child.pid)
                child.terminate()
                child.join(_TERMINATE_GRACE_S)
            if child.is_alive():
                logger.error("rq_worker_child_kill pid=%s", child.pid)
                child.kill()
                child.join(1.0)

    def run(self) -> None:
        """Supervise until a stop signal arrives, then shut the children down."""
        previous: dict[int, Any] = {}

        def _forward(signum: int, _frame: FrameType | None) -> None:
            self.request_stop(signum)

        try:
            for sig in (signal.SIGTERM, signal.SIGINT):
                previous[sig] = signal.signal(sig, _forward)
        except ValueError:  # not the main thread: the caller owns signals
            previous.clear()
        try:
            while not self._stopping:
                self.supervise_once()
                self._sleep(self._poll_interval)
        finally:
            if not self._stopping:  # leaving on an exception, not a signal
                self.request_stop()
            self._stopping = True
            self.shutdown()
            for signum, handler in previous.items():
                signal.signal(signum, handler)
