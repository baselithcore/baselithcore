"""Load-time admission gates for plugins.

Two checks decide whether a plugin may proceed to initialize: its declared
version compatibility and its declared config schema. Where they run decides
what a violation does:

* The bulk loader (``PluginLoader.load_all_plugins``) **fails closed**: the
  plugin is skipped.
* The hot-reload controller, which every boot, lazy activation, ``enable`` and
  ``reload`` goes through, follows ``BASELITH_PLUGIN_LOAD_GATES``: ``warn``
  (default) logs the violation and loads the plugin, ``enforce`` refuses it. The
  default becomes ``enforce`` in a later release.

``BASELITH_ENFORCE_PLUGIN_COMPAT=false`` / ``BASELITH_ENFORCE_PLUGIN_CONFIG=false``
downgrade one gate to a warning on every path, for an operator who needs to run
a deployment while a manifest is corrected.

Kept out of ``loader.py`` to respect the 500-line module cap.
"""

from __future__ import annotations

import os
from collections.abc import Collection
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

# Plugins declare min/max_core_version against the PUBLIC core release, which
# a downstream distribution (whose own _version differs) still ships verbatim.
from baselith.core._core_version import CORE_VERSION
from baselith.core.observability.logging import get_logger

from .config_file import HOST_KEYS
from .config_validation import is_config_enforcement_enabled, validate_plugin_config
from .interface import Plugin
from .version import check_plugin_compatibility, is_compat_enforcement_enabled

if TYPE_CHECKING:
    from .interface import PluginMetadata

logger = get_logger(__name__)

_STAGE_ENV = "BASELITH_PLUGIN_LOAD_GATES"


class GateStage(StrEnum):
    """What a violation does on the path a running host uses."""

    WARN = "warn"
    ENFORCE = "enforce"


def resolve_gate_stage(value: str | None = None) -> GateStage:
    """Map a configured value to a stage, defaulting to :attr:`GateStage.WARN`.

    Args:
        value: Raw setting; ``None`` reads ``BASELITH_PLUGIN_LOAD_GATES``.

    Returns:
        The selected stage. Anything unrecognised is ``warn``: a typo must not
        start refusing plugins that ran until now.
    """
    raw = os.environ.get(_STAGE_ENV, "") if value is None else value
    if raw.strip().lower() in {"enforce", "true", "1", "yes", "on", "strict"}:
        return GateStage.ENFORCE
    return GateStage.WARN


@dataclass(frozen=True, slots=True)
class GateViolation:
    """One gate a plugin did not satisfy.

    Attributes:
        gate: ``"compat"`` or ``"config"``.
        problems: The violated bounds or config fields, one sentence each.
        refused: Whether the plugin was refused because of it.
    """

    gate: str
    problems: list[str]
    refused: bool

    def as_dict(self) -> dict[str, Any]:
        """The form stored in the plugin's lifecycle metadata."""
        return asdict(self)


class PluginGateError(RuntimeError):
    """A plugin was refused by a load gate."""


class _Described(Protocol):
    """Anything carrying plugin metadata: an instance or a discovery record."""

    @property
    def metadata(self) -> PluginMetadata: ...


def is_config_gate_enforced() -> bool:
    """Whether an invalid plugin config blocks loading.

    Alias of :func:`baselith.core.plugins.config_validation.is_config_enforcement_enabled`,
    which owns the single reading of ``BASELITH_ENFORCE_PLUGIN_CONFIG``. The two
    used to answer differently for an unset environment — this one fail-closed,
    that one opt-in — which meant the same variable meant two things depending
    on which function you happened to call.

    Returns:
        True unless the environment explicitly disables enforcement.
    """
    return is_config_enforcement_enabled()


def _report(
    name: str,
    gate: str,
    problems: list[str],
    *,
    downgrade: str,
    downgraded: bool,
    stage: GateStage,
    violations: list[GateViolation] | None,
) -> bool:
    """Log a violation, record it, and say whether the plugin may still load."""
    detail = "; ".join(problems)
    refused = not downgraded and stage is GateStage.ENFORCE
    if violations is not None:
        violations.append(GateViolation(gate, problems, refused))
    subject = f"Plugin {name} failed the {gate} gate: {detail}."
    if refused:
        logger.error(
            f"{subject} It is not loaded. Set {downgrade}=false to downgrade "
            "this to a warning."
        )
    elif downgraded:
        logger.warning(f"{subject} It loads because {downgrade}=false.")
    else:
        logger.warning(
            f"{subject} It loads for now and will be refused in a later release. "
            f"Correct it, set {_STAGE_ENV}=enforce to refuse it already, or set "
            f"{downgrade}=false to keep loading it."
        )
    return not refused


def config_gate(
    plugin: Plugin,
    config: dict[str, Any],
    *,
    host_keys: Collection[str] = HOST_KEYS,
    stage: GateStage = GateStage.ENFORCE,
    violations: list[GateViolation] | None = None,
) -> bool:
    """Validate a plugin's config against its declared JSON Schema.

    Args:
        plugin: The plugin whose ``get_config_schema()`` applies.
        config: The configuration it is about to be initialized with.
        host_keys: Keys the host put in ``config``: its own (``HOST_KEYS``), and
            what it merged from the plugin's ``.env``. They are not held against a
            schema that does not declare them.
        stage: Whether a violation refuses the plugin or is only reported.
        violations: Collects the violation, when there is one.

    Returns:
        True when the plugin may proceed to initialize.
    """
    try:
        schema = plugin.get_config_schema()
    except Exception as e:  # defensive: a broken hook must not block loading
        logger.warning(f"Could not read config schema for {plugin.metadata.name}: {e}")
        return True

    if isinstance(schema, dict):
        undeclared = set(host_keys) - set(schema.get("properties") or {})
        config = {k: v for k, v in config.items() if k not in undeclared}
    problems = validate_plugin_config(schema, config)
    if not problems:
        return True
    return _report(
        plugin.metadata.name,
        "config",
        problems,
        downgrade="BASELITH_ENFORCE_PLUGIN_CONFIG",
        downgraded=not is_config_gate_enforced(),
        stage=stage,
        violations=violations,
    )


def compat_gate(
    plugin: _Described,
    available_versions: dict[str, str] | None,
    *,
    stage: GateStage = GateStage.ENFORCE,
    violations: list[GateViolation] | None = None,
) -> bool:
    """Check a plugin's core/plugin-dependency version compatibility.

    Args:
        plugin: The plugin, or its discovery record: the bounds can be read
            before any of its code is imported.
        available_versions: Version of every plugin that can satisfy a
            dependency; ``None`` checks the core bounds only, for a caller that
            judges dependencies itself.
        stage: Whether a violation refuses the plugin or is only reported.
        violations: Collects the violation, when there is one.

    Returns:
        True when the plugin may load.
    """
    md = plugin.metadata
    problems = check_plugin_compatibility(
        core_version=CORE_VERSION,
        min_core_version=md.min_core_version,
        max_core_version=md.max_core_version,
        plugin_dependencies=(
            None if available_versions is None else md.plugin_dependencies
        ),
        available_versions=available_versions,
    )
    if not problems:
        return True
    return _report(
        md.name,
        "compat",
        problems,
        downgrade="BASELITH_ENFORCE_PLUGIN_COMPAT",
        downgraded=not is_compat_enforcement_enabled(),
        stage=stage,
        violations=violations,
    )


# Five libraries were core dependencies "for plugins" although nothing in the
# core or the official plugins imported them; they moved to the
# ``plugin-compat`` extra. A third-party plugin that imported one without
# declaring it now fails with a bare ModuleNotFoundError, which names a module
# but not the remedy — missing_dependency_hint supplies it, for those names only.

#: Import name -> distribution name, for the libraries the core stopped
#: installing by default.
MOVED_TO_PLUGIN_COMPAT: dict[str, str] = {
    "defusedxml": "defusedxml",
    "email_validator": "email-validator",
    "markdown_it": "markdown-it-py",
    "networkx": "networkx",
    "sse_starlette": "sse-starlette",
}


def missing_dependency_hint(error: BaseException) -> str:
    """Return a remedy to append to a plugin load error, or ``""``.

    Args:
        error: The exception the plugin raised while its module executed.

    Returns:
        A sentence naming the ``plugin-compat`` extra and the
        ``python_dependencies`` manifest field when ``error`` is a missing
        module the core used to install; an empty string otherwise.
    """
    if not isinstance(error, ModuleNotFoundError) or not error.name:
        return ""
    distribution = MOVED_TO_PLUGIN_COMPAT.get(error.name.split(".", 1)[0])
    if distribution is None:
        return ""
    return (
        f" — '{distribution}' is no longer installed with baselith-core. "
        f"Add it to the plugin's python_dependencies, or install "
        f"baselith-core[plugin-compat] to restore the previous set."
    )
