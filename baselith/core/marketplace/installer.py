"""
Marketplace Plugin Installer.

Handles the physical installation of plugins from remote sources (Git),
validation of plugin structures, and dependency management.

``git`` and ``pip`` run with a scrubbed environment: ``pip install <dir>``
executes the cloned tree's build backend, third-party code that must not see
the secrets (``SECRET_KEY``, database and LLM credentials) this process exported
from ``.env``. They keep ``PATH``, ``HOME``, proxy and CA settings and
``PIP_*`` so installs still work (see :mod:`baselith.core.security.child_env`).
"""

import asyncio
import logging
import shutil
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePath
from urllib.parse import urlparse

from baselith.core.config.plugins import get_plugin_config, plugin_install_root
from baselith.core.marketplace.models import MarketplacePlugin
from baselith.core.security.child_env import PACKAGE_INSTALL_ENV, scrubbed_env

logger = logging.getLogger(__name__)


def _child_env() -> dict[str, str]:
    """The environment ``git`` and ``pip`` are started with."""
    return scrubbed_env(PACKAGE_INSTALL_ENV)


class InstallStatus(Enum):
    """Result status of a plugin installation."""

    SUCCESS = "success"
    FAILED = "failed"
    ALREADY_INSTALLED = "already_installed"
    VALIDATION_ERROR = "validation_error"


@dataclass
class InstallResult:
    """Details of a plugin installation attempt."""

    status: InstallStatus
    plugin_id: str
    destination: Path | None = None
    error: str | None = None


class PluginInstaller:
    """
    Handles the lifecycle of plugin installation from the marketplace.
    """

    def __init__(self) -> None:
        self.config = get_plugin_config()
        # Not ``plugins_path``: that may resolve to the installed package,
        # which is read-only territory (see plugin_install_root).
        self.plugins_dir = plugin_install_root(self.config)

    def _ensure_plugins_dir(self) -> None:
        """Ensure the plugins directory exists."""
        self.plugins_dir.mkdir(parents=True, exist_ok=True)

    def _resolve_plugin_dir(self, plugin_name: str) -> Path:
        """
        Resolve a plugin directory and ensure it stays within plugins_dir.

        Plugin names are treated as a single directory segment only. This
        prevents marketplace metadata or CLI input from escaping the plugins
        root via absolute paths or traversal sequences.
        """
        pure_name = PurePath(plugin_name)
        if (
            not plugin_name
            or pure_name.is_absolute()
            or len(pure_name.parts) != 1
            or pure_name.parts[0] in {"", ".", ".."}
        ):
            raise ValueError(f"Invalid plugin name: {plugin_name!r}")

        plugins_root = self.plugins_dir.resolve()
        plugin_dir = (plugins_root / pure_name.parts[0]).resolve()
        try:
            plugin_dir.relative_to(plugins_root)
        except ValueError as exc:
            raise ValueError(
                f"Plugin path escapes configured plugins directory: {plugin_name!r}"
            ) from exc
        return plugin_dir

    def _validate_git_url(self, git_url: str) -> None:
        """Reject unsafe clone URLs before invoking git."""
        parsed = urlparse(git_url)
        if parsed.scheme != "https":
            raise ValueError("Plugin git_url must use https")
        if parsed.username or parsed.password:
            raise ValueError("Plugin git_url must not embed credentials")
        if not parsed.netloc:
            raise ValueError("Plugin git_url must include a valid host")

    async def install(
        self, plugin: MarketplacePlugin, branch: str = "main", *, force: bool = False
    ) -> InstallResult:
        """
        Install a plugin from its git repository.

        Args:
            plugin: Marketplace entry to install (must carry a ``git_url``).
            branch: Git ref to clone (``--version`` on the CLI), default ``main``.
            force: Remove an existing installation at the destination before
                cloning instead of returning ``ALREADY_INSTALLED``.
        """
        if not plugin.git_url:
            return InstallResult(
                status=InstallStatus.FAILED,
                plugin_id=plugin.id,
                error="Plugin does not have a git URL",
            )

        self._ensure_plugins_dir()
        try:
            plugin_dest = self._resolve_plugin_dir(plugin.name)
        except ValueError as exc:
            return InstallResult(
                status=InstallStatus.VALIDATION_ERROR,
                plugin_id=plugin.id,
                error=str(exc),
            )

        if plugin_dest.exists():
            if not force:
                return InstallResult(
                    status=InstallStatus.ALREADY_INSTALLED,
                    plugin_id=plugin.id,
                    destination=plugin_dest,
                )
            logger.info(f"Overwriting existing plugin at {plugin_dest} (--force)")
            shutil.rmtree(plugin_dest)

        logger.info(f"Installing plugin {plugin.name} from {plugin.git_url}")

        try:
            self._validate_git_url(plugin.git_url)
            # Clone repository
            process = await asyncio.create_subprocess_exec(
                "git",
                "clone",
                "--depth",
                "1",
                "-b",
                branch,
                plugin.git_url,
                str(plugin_dest),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_child_env(),
            )
            stdout, stderr = await process.communicate()

            if process.returncode != 0:
                error_msg = stderr.decode().strip()
                logger.error(f"Git clone failed for {plugin.name}: {error_msg}")
                return InstallResult(
                    status=InstallStatus.FAILED,
                    plugin_id=plugin.id,
                    error=f"Git clone failed: {error_msg}",
                )

            # Cleanup .git directory to keep it as a simple directory
            shutil.rmtree(plugin_dest / ".git", ignore_errors=True)

            # Verify integrity BEFORE any pip build hook can execute. `pip
            # install <dir>` runs the plugin's build backend (arbitrary code),
            # so a tampered/unsigned plugin must be rejected here — not only
            # later at load time. Fails closed in strict mode
            # (BASELITH_REQUIRE_SIGNED_PLUGINS) and whenever a declared hash
            # does not match.
            if not self._verify_integrity_pre_install(plugin_dest):
                shutil.rmtree(plugin_dest, ignore_errors=True)
                return InstallResult(
                    status=InstallStatus.FAILED,
                    plugin_id=plugin.id,
                    error="Integrity verification failed before install (see logs)",
                )

            # Install dependencies if pyproject.toml exists
            if (plugin_dest / "pyproject.toml").exists():
                logger.info(f"Installing dependencies for {plugin.name}")
                # We use 'pip install -e' or just 'pip install' depending on environment
                # For core, we usually want them installed in the current environment
                # Use the running interpreter's pip (sys.executable -m pip) so
                # deps land in the active environment and a rogue ``pip`` on
                # PATH cannot be invoked instead.
                dep_process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "--disable-pip-version-check",
                    "--no-cache-dir",
                    str(plugin_dest),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=_child_env(),
                )
                _dep_stdout, dep_stderr = await dep_process.communicate()
                if dep_process.returncode != 0:
                    error_msg = dep_stderr.decode().strip() or "pip install failed"
                    logger.error(
                        "Dependency installation failed for %s: %s",
                        plugin.name,
                        error_msg,
                    )
                    shutil.rmtree(plugin_dest, ignore_errors=True)
                    return InstallResult(
                        status=InstallStatus.FAILED,
                        plugin_id=plugin.id,
                        error=f"Dependency installation failed: {error_msg}",
                    )

            return InstallResult(
                status=InstallStatus.SUCCESS,
                plugin_id=plugin.id,
                destination=plugin_dest,
            )

        except Exception as e:
            logger.exception(f"Unexpected error installing plugin {plugin.name}")
            # Cleanup on failure
            if plugin_dest.exists():
                shutil.rmtree(plugin_dest, ignore_errors=True)
            return InstallResult(
                status=InstallStatus.FAILED, plugin_id=plugin.id, error=str(e)
            )

    def _verify_integrity_pre_install(self, plugin_dest: Path) -> bool:
        """Verify the cloned plugin against its manifest hash / signing policy.

        Runs before ``pip install`` so a tampered or (in strict mode) unsigned
        plugin is rejected before its build backend can execute arbitrary code.

        Two gates, both before the build hook can run:

        1. **Integrity** — the tree matches the manifest's ``integrity_sha256``.
           This alone is weak against a hostile registry: the hash is
           self-declared, so whoever tampered with the tree also recomputed it.
        2. **Publisher signature** — ``enforce_plugin_signature`` requires the
           manifest's ``signature_ed25519`` to verify against a pinned trust
           root when ``BASELITH_REQUIRE_PLUGIN_SIGNATURES`` is enabled. This is
           what actually stops registry-supplied RCE: an attacker who forges the
           hash cannot forge the signature. It is a no-op (returns True) when
           enforcement is disabled, so the default behaviour is unchanged.

        Fails closed on any error.
        """
        try:
            from baselith.core.plugins._metadata import PluginMetadata
            from baselith.core.plugins.integrity import verify_plugin_integrity
            from baselith.core.plugins.signing import enforce_plugin_signature

            expected_hash: str | None = None
            signature: str | None = None
            plugin_name = plugin_dest.name
            for name in ("manifest.yaml", "manifest.yml", "manifest.json"):
                manifest_path = plugin_dest / name
                if manifest_path.exists():
                    metadata = PluginMetadata.from_file(manifest_path)
                    expected_hash = metadata.integrity_sha256
                    signature = metadata.signature_ed25519
                    plugin_name = metadata.name or plugin_name
                    break

            if not verify_plugin_integrity(plugin_dest, expected_hash):
                return False
            # Publisher-authenticity gate: refuse registry-supplied code that is
            # unsigned or not signed by a pinned trust root, before pip's build
            # backend executes. No-op unless signature enforcement is enabled.
            return enforce_plugin_signature(plugin_name, expected_hash, signature)
        except Exception:
            logger.exception(
                "Integrity pre-install verification errored; refusing install"
            )
            return False

    async def uninstall(self, plugin_name: str) -> bool:
        """
        Remove a plugin directory.
        """
        self._ensure_plugins_dir()
        try:
            plugin_dir = self._resolve_plugin_dir(plugin_name)
        except ValueError as e:
            logger.warning(f"Refusing to uninstall plugin with invalid name: {e}")
            return False

        if plugin_dir.exists() and plugin_dir.is_dir():
            try:
                # Try to uninstall from pip first if it was installed as a
                # package. Async subprocess + to_thread keep the event loop
                # free during pip and the directory removal.
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "pip",
                    "uninstall",
                    "-y",
                    plugin_name,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=_child_env(),
                )
                await proc.wait()
                await asyncio.to_thread(shutil.rmtree, plugin_dir)
                return True
            except Exception as e:
                logger.error(f"Failed to uninstall plugin {plugin_name}: {e}")
                return False
        return False
