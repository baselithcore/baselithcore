"""Apply drivers: the interface, the registry and the router in front of them.

``CoreComposeDriver`` is imported on first use: only an updater configured for
a Docker Compose stack needs it, and the API process imports this package at
startup.
"""

from typing import TYPE_CHECKING, Any

from .base import (
    CORE_COMPOSE_DRIVER,
    CORE_HOST_DRIVER,
    PLUGIN_OVERLAY_DRIVER,
    ApplyDriver,
)
from .core_host import CoreHostDriver
from .registry import (
    DriverRegistry,
    UnknownDriver,
    get_driver,
    register_driver,
    registered_drivers,
)
from .router import CORE_DRIVER_UNAVAILABLE, UNKNOWN_DRIVER, DriverRouter

if TYPE_CHECKING:
    from .core_compose import CoreComposeDriver


def __getattr__(name: str) -> Any:
    if name == "CoreComposeDriver":
        from .core_compose import CoreComposeDriver

        return CoreComposeDriver
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "CORE_COMPOSE_DRIVER",
    "CORE_DRIVER_UNAVAILABLE",
    "CORE_HOST_DRIVER",
    "PLUGIN_OVERLAY_DRIVER",
    "UNKNOWN_DRIVER",
    "ApplyDriver",
    "CoreComposeDriver",
    "CoreHostDriver",
    "DriverRegistry",
    "DriverRouter",
    "UnknownDriver",
    "get_driver",
    "register_driver",
    "registered_drivers",
]
