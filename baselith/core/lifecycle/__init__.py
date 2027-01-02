"""
Lifecycle management package.

Provides protocols, mixins, and error definitions for managing
the lifecycle of agents and components in the framework.
"""

from typing import TYPE_CHECKING, Final

from baselith.core._lazy import lazy_exports

if TYPE_CHECKING:  # pragma: no cover - the eager view, for type checkers
    from .drain import (
        install_drain_signal_hook,
        is_draining,
        mark_draining,
        wait_for_drain,
    )
    from .errors import (
        AgentError,
        BaseFrameworkError,
        FatalError,
        FrameworkErrorCode,
        LifecycleError,
        RecoverableError,
    )
    from .mixins import LifecycleMixin
    from .protocols import AgentHooks, AgentLifecycle, AgentState, HealthStatus
    from .role import ProcessRole, process_role, set_process_role

#: Resolved on first access: a queue worker needs one error class of this
#: package, not the agent mixins and the server drain.
_EXPORTS: Final[dict[str, str]] = {
    "install_drain_signal_hook": "drain",
    "is_draining": "drain",
    "mark_draining": "drain",
    "wait_for_drain": "drain",
    "AgentError": "errors",
    "BaseFrameworkError": "errors",
    "FatalError": "errors",
    "FrameworkErrorCode": "errors",
    "LifecycleError": "errors",
    "RecoverableError": "errors",
    "LifecycleMixin": "mixins",
    "AgentHooks": "protocols",
    "AgentLifecycle": "protocols",
    "AgentState": "protocols",
    "HealthStatus": "protocols",
    "ProcessRole": "role",
    "process_role": "role",
    "set_process_role": "role",
}

__getattr__ = lazy_exports(__name__, _EXPORTS)


def __dir__() -> list[str]:
    """Every name of the package, so ``dir()`` sees the ones not yet resolved."""
    return sorted({*globals(), *_EXPORTS})


__all__ = [
    # Protocols & Data Structures
    "AgentLifecycle",
    "AgentHooks",
    "AgentState",
    "HealthStatus",
    # Mixins
    "LifecycleMixin",
    # Server drain (graceful shutdown of long-lived streams)
    "install_drain_signal_hook",
    "is_draining",
    "mark_draining",
    "wait_for_drain",
    # What the process is for
    "ProcessRole",
    "process_role",
    "set_process_role",
    # Errors
    "FrameworkErrorCode",
    "BaseFrameworkError",
    "LifecycleError",
    "AgentError",
    "RecoverableError",
    "FatalError",
]
