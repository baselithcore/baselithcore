"""Declared capabilities for a plugin, and the staged rollout that enforces them.

A plugin runs **in-process with the host's full authority**: any egress host,
any file, any secret in the environment, any tool. The manifest already proves
*which code* is running — ``integrity_sha256`` is verified before
``exec_module`` and an Ed25519 signature can be required — but integrity
answers "is this the code the author shipped?", never "should this code be able
to reach ``169.254.169.254``?".

A ``permissions:`` block answers the second question::

    permissions:
      network:
        egress: ["api.github.com", "*.openai.com"]
      tools: ["search_knowledge_base", "scrape_url"]
      secrets: ["GITHUB_TOKEN"]
      filesystem: ["./data/plugins/my-plugin"]
      tool_hooks: ["args"]

**The rollout is staged, so an upgrade breaks nothing**
(``BASELITH_PLUGIN_PERMISSIONS``):

``off``
    Declarations are parsed and exposed, never consulted.
``warn`` *(default)*
    A call outside the declared set is logged once per plugin and host, and
    proceeds. This is the observation window: an operator sees what their
    plugins actually reach before anything is denied.
``enforce``
    A plugin that **declared** a block is held to it — an undeclared egress
    host raises. A plugin that declared **nothing** is untouched: undeclared
    means "not migrated yet", not "denied everything", so flipping the flag
    cannot brick every plugin written before this existed. The same shape as
    ``BASELITH_REQUIRE_SIGNED_PLUGINS``.

Three of the four blocks are enforced, each at the one choke point the
framework owns: ``network.egress`` through :mod:`baselith.core.security.ssrf`, ``tools``
through :func:`baselith.core.orchestration.enforcement.enforce_tool_invocation`, and
``secrets`` through :func:`baselith.core.security.secrets.get_secret` (see
:mod:`baselith.core.plugins.access`). ``filesystem`` is parsed, exposed to the
marketplace and reported by the CLI, but **not** refused: file access is
``open()``, with no comparable choke point, and a guard there would imply a
guarantee that does not exist. The plugins documentation says so plainly rather
than implying otherwise.

``tool_hooks`` is not a rollout-staged block: ``args`` there is one of the
conditions under which the plugin's tool hooks may read redacted argument and
result views (:mod:`baselith.core.plugins.hook_grants`). Declaring it grants
nothing on its own; the operator's ``configs/plugins.yaml`` must grant it too.

None of this is containment. A plugin runs in-process and can read
``os.environ`` directly; what the declaration buys is that the framework's own
paths are held to it, and that an operator can read a manifest and know what a
plugin says it needs.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from baselith.core.orchestration.run_policy import RunPolicy

__all__ = [
    "PermissionMode",
    "PluginPermissions",
    "PluginRuntime",
    "parse_permissions",
    "resolve_permission_mode",
]

WILDCARD = "*"
#: Environment variable selecting the rollout stage.
MODE_ENV_VAR = "BASELITH_PLUGIN_PERMISSIONS"


class PermissionMode(str, Enum):
    """How strictly declared permissions are applied."""

    OFF = "off"
    WARN = "warn"
    ENFORCE = "enforce"

    @property
    def enforces(self) -> bool:
        """Whether a call outside the declared set is refused."""
        return self is PermissionMode.ENFORCE


def resolve_permission_mode(value: str | None = None) -> PermissionMode:
    """Map a configured value to a mode, defaulting to :attr:`PermissionMode.WARN`.

    Args:
        value: Raw setting; ``None`` reads ``BASELITH_PLUGIN_PERMISSIONS``.

    Returns:
        The selected mode; unset or empty is ``warn``. Anything unrecognised
        is ``enforce``, and is logged: whoever mistyped ``enforce`` meant to
        refuse, and a typo must not leave that control off.
    """
    if value is None:
        import os

        value = os.environ.get(MODE_ENV_VAR, "")
    normalized = (value or "").strip().lower()
    if normalized in {"enforce", "true", "1", "yes", "on", "strict"}:
        return PermissionMode.ENFORCE
    if normalized in {"off", "false", "0", "no", "none", "disabled"}:
        return PermissionMode.OFF
    if normalized not in {"", PermissionMode.WARN.value}:
        _report_unknown_mode(normalized)
        return PermissionMode.ENFORCE
    return PermissionMode.WARN


@lru_cache(maxsize=8)
def _report_unknown_mode(value: str) -> None:
    """Log a mode nobody defined, once per value: every guarded call asks."""
    from baselith.core.observability.logging import get_logger

    get_logger(__name__).error(
        "plugin_permission_mode_unknown",
        extra={
            "setting": MODE_ENV_VAR,
            "value": value,
            "applied": PermissionMode.ENFORCE.value,
            "expected": [mode.value for mode in PermissionMode],
        },
    )


def _string_tuple(raw: Any, *, lower: bool = False) -> tuple[str, ...]:
    """Coerce a manifest list to a clean tuple of non-empty strings."""
    if not isinstance(raw, list | tuple):
        return ()
    out: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            continue
        value = entry.strip()
        if not value:
            continue
        out.append(value.lower() if lower else value)
    return tuple(out)


def _host_matches(pattern: str, host: str) -> bool:
    """Whether ``host`` satisfies one egress pattern.

    ``*`` grants everything. ``*.example.com`` matches any **sub**domain, not
    the apex and — crucially — not ``api.example.com.evil.net``, which a naive
    ``endswith`` check would wave through.
    """
    if pattern == WILDCARD:
        return True
    if pattern.startswith("*."):
        suffix = pattern[1:]  # ".example.com"
        return host.endswith(suffix) and len(host) > len(suffix)
    return host == pattern


@dataclass(frozen=True)
class PluginPermissions:
    """What a plugin declared it needs. Immutable: a plugin cannot widen itself."""

    declared: bool = False
    network_egress: tuple[str, ...] = field(default_factory=tuple)
    tools: tuple[str, ...] = field(default_factory=tuple)
    secrets: tuple[str, ...] = field(default_factory=tuple)
    filesystem: tuple[str, ...] = field(default_factory=tuple)
    #: Tool-hook capabilities asked for (``args``: read argument/result views).
    tool_hooks: tuple[str, ...] = field(default_factory=tuple)

    def allows_host(self, host: str) -> bool:
        """Whether ``host`` is inside the declared egress set."""
        target = (host or "").strip().lower()
        if not target:
            return False
        return any(_host_matches(pattern, target) for pattern in self.network_egress)

    def allows_tool(self, name: str) -> bool:
        """Whether ``name`` is inside the declared tool set."""
        return WILDCARD in self.tools or name in self.tools

    def allows_secret(self, name: str) -> bool:
        """Whether ``name`` is inside the declared secret set (case-sensitive)."""
        return WILDCARD in self.secrets or name in self.secrets

    def egress_denied(self, host: str, mode: PermissionMode) -> bool:
        """Whether an outbound call to ``host`` must be refused.

        A plugin that declared nothing is never denied — undeclared means "not
        migrated yet". Only a plugin that opted in is held to what it wrote.
        """
        if not mode.enforces or not self.declared:
            return False
        return not self.allows_host(host)

    def summary(self) -> dict[str, Any]:
        """A JSON-friendly view for the marketplace and the CLI."""
        return {
            "declared": self.declared,
            "network_egress": list(self.network_egress),
            "tools": list(self.tools),
            "secrets": list(self.secrets),
            "filesystem": list(self.filesystem),
            "tool_hooks": list(self.tool_hooks),
        }


def parse_permissions(raw: Any) -> PluginPermissions:
    """Read a manifest ``permissions:`` block.

    Tolerant by design, like every other manifest normalizer here: a malformed
    declaration grants nothing rather than aborting plugin load. The difference
    between *absent* and *empty* is load-bearing — ``permissions: {}`` is a
    plugin stating it needs nothing, while no block at all is a plugin that
    predates the mechanism.

    Args:
        raw: The manifest value, or ``None`` when the key is absent.

    Returns:
        The parsed declaration.
    """
    if raw is None:
        return PluginPermissions()
    if not isinstance(raw, dict):
        # A non-mapping is malformed, not a statement of intent: treat it as an
        # empty declaration so `enforce` denies rather than silently allows.
        return PluginPermissions(declared=True)

    network = raw.get("network")
    egress = network.get("egress") if isinstance(network, dict) else None
    return PluginPermissions(
        declared=True,
        network_egress=_string_tuple(egress, lower=True),
        tools=_string_tuple(raw.get("tools")),
        secrets=_string_tuple(raw.get("secrets")),
        filesystem=_string_tuple(raw.get("filesystem")),
        tool_hooks=_string_tuple(raw.get("tool_hooks")),
    )


class PluginRuntime(BaseModel):
    """A manifest's ``runtime:`` block: less than the deployment would allow.

    Each field lowers one ceiling of the run policy while the plugin is at work.
    There is none that raises one, and a value above the deployment's is ignored
    with a warning (an error where the policy is strict).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_iterations: int | None = Field(default=None, ge=1)
    max_tool_calls: int | None = Field(default=None, ge=0)
    budget_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    max_tokens: int | None = Field(default=None, ge=1)
    max_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    autonomy: Literal["supervised", "semi_autonomous", "fully_autonomous"] | None = None
    allowed_tools: tuple[str, ...] | None = None
    denied_tools: tuple[str, ...] = ()

    def policy(self, plugin: str) -> RunPolicy:
        """The block as a :class:`~baselith.core.orchestration.run_policy.RunPolicy`."""
        from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
        from baselith.core.orchestration.run_policy import OPEN_LIMITS, RunPolicy

        caps = self.model_dump(
            include=set(vars(OPEN_LIMITS)), exclude_none=True, exclude_unset=True
        )
        return RunPolicy(
            name=plugin,
            limits=replace(OPEN_LIMITS, **caps),
            autonomy=(
                None
                if self.autonomy is None
                else AutonomyPolicy(level=AutonomyLevel[self.autonomy.upper()])
            ),
            allowed_tools=(
                None if self.allowed_tools is None else frozenset(self.allowed_tools)
            ),
            denied_tools=frozenset(self.denied_tools),
        )
