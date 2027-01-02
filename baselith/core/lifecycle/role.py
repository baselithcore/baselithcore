"""What this process is for: answering requests, or running queued jobs.

Both host plugins, so a plugin's ``initialize`` runs in both. In a queue worker it
runs in the short-lived process of each agent job, several of which may be alive at
once. Something there must be only one of (a poller, a scheduler, a socket to an
outside service) belongs to the API::

    from baselith.core.lifecycle import ProcessRole, process_role

    if process_role() is not ProcessRole.WORKER:
        self.spawn_task(self._poll(), name="poll")
"""

from __future__ import annotations

from enum import StrEnum

__all__ = ["ProcessRole", "process_role", "set_process_role"]


class ProcessRole(StrEnum):
    """The roles a BaselithCore process can have."""

    API = "api"
    WORKER = "worker"
    #: A script, the CLI, a test: nothing declared what the process is.
    OTHER = "other"


_role = ProcessRole.OTHER


def process_role() -> ProcessRole:
    """The role this process started in."""
    return _role


def set_process_role(role: ProcessRole) -> None:
    """Declare the role; called once, by whatever starts the process."""
    global _role
    _role = role
