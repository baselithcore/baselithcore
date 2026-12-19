"""Apply drivers: the interface, the registry and the router in front of them."""

from .base import (
    CORE_COMPOSE_DRIVER,
    CORE_HOST_DRIVER,
    PLUGIN_OVERLAY_DRIVER,
    ApplyDriver,
)
from .core_compose import CoreComposeDriver
from .core_host import CoreHostDriver
from .registry import (
    DriverRegistry,
    UnknownDriver,
    get_driver,
    register_driver,
    registered_drivers,
)
from .router import CORE_DRIVER_UNAVAILABLE, UNKNOWN_DRIVER, DriverRouter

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
