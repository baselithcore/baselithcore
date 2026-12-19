"""Which core driver the updater registers, and how it is built.

With ``UPDATE_APPLY_CORE_ENABLED`` on, the updater registers exactly one core
driver: ``core-host`` (a git checkout under systemd, the default) or, with
``UPDATE_APPLY_CORE_DRIVER=compose``, ``core-compose`` (a Docker Compose
stack switched to the release's signed image digest). The router hands
every core run to the one registered here (:func:`core_driver_name`). Both
are built on first use. An incomplete compose configuration registers
nothing, so a core run fails ``core_driver_unavailable`` before anything is
touched, and the updater still starts.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from baselith.core.config.plugin_update_apply import UpdateApplyConfig

from ._io import subprocess_runner
from .drivers import CORE_COMPOSE_DRIVER, CORE_HOST_DRIVER, DriverRegistry
from .store import RunStore

if TYPE_CHECKING:
    from ..sources import GitHubReleaseSource
    from .drivers import CoreComposeDriver, CoreHostDriver


def core_driver_name(config: UpdateApplyConfig) -> str:
    """The registry name of the core driver ``config`` selects."""
    return CORE_COMPOSE_DRIVER if config.core_driver == "compose" else CORE_HOST_DRIVER


def register_core_driver(
    registry: DriverRegistry,
    config: UpdateApplyConfig,
    store: RunStore,
    source: GitHubReleaseSource,
    probe: Callable[[], Awaitable[int]],
) -> None:
    """Register the selected core driver (built on first use) under its name."""
    from baselith.core import _version
    from baselith.core._core_version import CORE_VERSION
    from baselith.core.config.plugin_updates import get_plugin_update_config

    from .._core_state import distribution_keys
    from ..distribution import distribution_name
    from ..distribution_manifest import PUBLIC_CORE_NAME
    from ..upgrade import detect_install_method
    from .drivers._fetch import GitHubDistributionFetcher

    update_cfg = get_plugin_update_config()
    name = distribution_name()
    slug = (
        update_cfg.distribution_update_repo if name else update_cfg.core_update_repo
    ).strip()
    method, _ = detect_install_method(update_cfg)
    fetcher = GitHubDistributionFetcher(source, slug)
    signed_for = name or PUBLIC_CORE_NAME
    framework = str(_version.__version__)

    if config.core_driver == "compose":
        from .drivers._compose import ComposeStack

        stack = ComposeStack.from_config(config)
        if stack is None:  # nothing registered: a core run fails untouched
            return

        def build_compose() -> CoreComposeDriver:
            from .drivers import CoreComposeDriver
            from .drivers._compose import subprocess_docker

            return CoreComposeDriver(
                store=store,
                config=config,
                stack=stack,
                runner=subprocess_runner,
                docker=subprocess_docker,
                fetcher=fetcher,
                probe=probe,
                trusted_keys=distribution_keys,
                distribution_name=signed_for,
                core_version=CORE_VERSION,
                framework_version=framework,
                install_method=method,
            )

        registry.register(CORE_COMPOSE_DRIVER, build_compose)
        return

    def build_host() -> CoreHostDriver:
        from .drivers import CoreHostDriver
        from .drivers._git import checkout_root, subprocess_git

        return CoreHostDriver(
            store=store,
            config=config,
            git=subprocess_git,
            runner=subprocess_runner,
            fetcher=fetcher,
            probe=probe,
            trusted_keys=distribution_keys,
            distribution_name=signed_for,
            repo_root=checkout_root(),
            core_version=CORE_VERSION,
            framework_version=framework,
            install_method=method,
        )

    registry.register(CORE_HOST_DRIVER, build_host)


__all__ = ["core_driver_name", "register_core_driver"]
