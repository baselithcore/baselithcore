"""Who may read the argument and result views of tool hooks.

A tool hook normally learns a tool's name, category and an argument digest.
A hook registered with ``wants_args=True`` asks for more: a masked,
bounded, frozen copy of the arguments and of the observation
(:mod:`baselith.core.orchestration.hook_views`). That is still data about
every call of every tenant.

**Before anything is decided**, a plugin lookup must be installed (by
:func:`baselith.core.plugins.guards.install_plugin_guards`, once every plugin
has loaded) and must know the plugin. While either is missing, or when a
check fails for a reason that may pass (the lookup raises, the operator config
exists but cannot be read, hashing hits an I/O error), the answer is
*undecided*: the hook gets no view and the registry asks again later. Nothing
transient is ever remembered as a refusal.

Once the plugin is known, the view is granted only when **all four** hold;
the first that fails is the refusal's recorded reason:

1. its manifest says ``system: true`` (platform machinery, admin-only);
2. its manifest declares ``permissions.tool_hooks: [args]``;
3. the plugin directory verifies against the manifest's **content hash**
   (``integrity_sha256``) in strict mode — strict ignores
   ``BASELITH_SKIP_INTEGRITY_CHECK`` and refuses a missing or legacy-surface
   hash. A content hash proves the tree matches its manifest, not who wrote
   it: anyone who can edit the tree can recompute it. So when the deployment
   configures publisher trust (``BASELITH_PLUGIN_TRUST_ROOTS``,
   ``BASELITH_PLUGIN_TRUST_STORE`` or ``BASELITH_REQUIRE_PLUGIN_SIGNATURES``),
   the manifest's ``signature_ed25519`` must also be a **trusted signature**:
   it must verify over the hash against a usable trust root scoped to the
   plugin. The grant's reason says which of the two was verified;
4. the operator lists ``tool_hooks.args`` under ``grants:`` in
   ``configs/plugins.yaml``, in a block named **exactly** as the plugin's
   registry name (no directory name, no ``-``/``_`` alias).

Default: nobody. The registry remembers a grant until the plugin lifecycle
forgets it (unload, reload, disable) and a refusal for a short TTL
(:mod:`baselith.core.orchestration.hook_grant_cache`). The checks run cheapest
first (manifest flags, the operator grant, then the hash and the signature).
Hashing and reading the trust store are blocking I/O: the registry calls
:func:`resolve_hook_args_grant` off the event loop.
"""

from __future__ import annotations

import types
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.hook_decisions import HookArgsGrant

logger = get_logger(__name__)

__all__ = [
    "ARGS_CAPABILITY",
    "OPERATOR_GRANT",
    "HookGrantSubject",
    "HookPluginLookup",
    "hook_defined_by",
    "is_hook_args_granted",
    "registry_hook_lookup",
    "resolve_hook_args_grant",
    "set_hook_plugin_lookup",
]

#: The ``permissions.tool_hooks`` entry a manifest declares.
ARGS_CAPABILITY: Final = "args"
#: The entry the operator lists under the plugin's ``grants:``.
OPERATOR_GRANT: Final = "tool_hooks.args"


@dataclass(frozen=True)
class HookGrantSubject:
    """What the grant needs to know about one loaded plugin.

    Attributes:
        name: Registry name.
        system: The manifest's ``system`` flag.
        tool_hooks: The manifest's ``permissions.tool_hooks`` entries.
        integrity_sha256: The manifest's content hash, if any.
        directory: The plugin directory the hash covers.
        signature_ed25519: The publisher's Ed25519 signature over the hash.
    """

    name: str
    system: bool = False
    tool_hooks: tuple[str, ...] = field(default_factory=tuple)
    integrity_sha256: str | None = None
    directory: Path | None = None
    signature_ed25519: str | None = None


#: Lookup from plugin name to its grant subject (``None`` when unknown).
HookPluginLookup = Callable[[str], "HookGrantSubject | None"]
_LOOKUP: HookPluginLookup | None = None


def _safe(value: str) -> str:
    from baselith.core.utils.logsafe import sanitize_log_value

    return str(sanitize_log_value(value))


def _text_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def set_hook_plugin_lookup(lookup: HookPluginLookup | None) -> None:
    """Install (or clear, with ``None``) the plugin lookup the grant reads."""
    global _LOOKUP
    _LOOKUP = lookup


def registry_hook_lookup(registry: Any) -> HookPluginLookup:
    """A lookup reading a loaded plugin registry.

    Args:
        registry: Anything with ``get(name)`` returning a plugin with
            ``metadata`` and, optionally, ``get_plugin_directory(name)``.

    Returns:
        The lookup to pass to :func:`set_hook_plugin_lookup`.
    """

    def _subject(name: str) -> HookGrantSubject | None:
        plugin = registry.get(name)
        if plugin is None:
            return None
        metadata = plugin.metadata
        permissions = getattr(metadata, "permissions", None)
        directory_of = getattr(registry, "get_plugin_directory", None)
        directory = directory_of(name) if callable(directory_of) else None
        return HookGrantSubject(
            name=name,
            system=getattr(metadata, "system", False) is True,
            tool_hooks=tuple(getattr(permissions, "tool_hooks", ()) or ()),
            integrity_sha256=_text_or_none(getattr(metadata, "integrity_sha256", None)),
            directory=Path(directory) if directory is not None else None,
            signature_ed25519=_text_or_none(
                getattr(metadata, "signature_ed25519", None)
            ),
        )

    return _subject


def _subject_for(owner: str) -> HookGrantSubject | None:
    """The owner's subject, or None (undecided) when it cannot be read now."""
    lookup = _LOOKUP
    if lookup is None:
        return None
    try:
        return lookup(owner)
    except Exception:
        # Transient by assumption: undecided, asked again later, never a
        # cached refusal.
        logger.warning(
            "tool_hook_grant_lookup_failed owner=%s", _safe(owner), exc_info=True
        )
        return None


def _operator_granted(owner: str) -> bool | None:
    """Whether ``configs/plugins.yaml`` grants ``tool_hooks.args`` to ``owner``.

    The block must be named exactly ``owner`` (the registry name): no
    directory name and no ``-``/``_`` alias, so a look-alike plugin cannot
    inherit another's grant. A missing file is a definitive "no"; a file that
    exists but cannot be read or parsed is undecided (``None``).
    """
    import yaml

    from baselith.core.plugins.config_file import resolve_plugin_config_path

    try:
        path = resolve_plugin_config_path()
    except ValueError:
        return None
    if not path.exists():
        return False
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        logger.warning("tool_hook_grant_config_unreadable path=%s", _safe(str(path)))
        return None
    if not isinstance(loaded, dict):
        return None
    block = loaded.get(owner)
    if not isinstance(block, dict):
        return False
    grants = block.get("grants")
    return isinstance(grants, list | tuple) and OPERATOR_GRANT in grants


def _signature_verdict(subject: HookGrantSubject) -> HookArgsGrant | str:
    """A refusal, or the name of what was verified beyond the content hash.

    Only when the deployment configures publisher trust (trust roots or a
    trust store, or ``BASELITH_REQUIRE_PLUGIN_SIGNATURES``) is a signature
    demanded; otherwise the content hash is all that can be checked.
    """
    from baselith.core.plugins.signing import (
        is_signature_required,
        load_trust_roots,
        load_trusted_keys,
        verify_plugin_signature,
    )

    configured = load_trusted_keys()
    if not configured and not is_signature_required():
        return "content hash"
    if not configured:
        return HookArgsGrant(
            False,
            "a trusted signature is required but no trust root is configured",
        )
    if not subject.signature_ed25519:
        return HookArgsGrant(
            False,
            "a trusted signature is required (trust roots are configured) and "
            "the manifest carries no signature_ed25519",
        )
    if not verify_plugin_signature(
        subject.integrity_sha256 or "",
        subject.signature_ed25519,
        load_trust_roots(subject.name),
    ):
        return HookArgsGrant(
            False,
            "signature_ed25519 is not a trusted signature: it does not verify "
            "against a usable trust root scoped to the plugin",
        )
    return "content hash and trusted signature"


def _verified(subject: HookGrantSubject) -> HookArgsGrant | None:
    """Content hash (and trusted signature when configured), or undecided."""
    from baselith.core.plugins.integrity import verify_plugin_integrity

    if subject.directory is None:
        return HookArgsGrant(False, "the plugin directory is unknown")
    try:
        # strict=True: BASELITH_SKIP_INTEGRITY_CHECK is not honoured, and an
        # unsigned or legacy-surface hash is refused.
        intact = verify_plugin_integrity(
            subject.directory, subject.integrity_sha256, strict=True
        )
        if not intact:
            return HookArgsGrant(
                False, "the plugin does not verify against its content hash"
            )
        verdict = _signature_verdict(subject)
    except Exception:
        logger.warning(
            "tool_hook_grant_check_failed owner=%s", _safe(subject.name), exc_info=True
        )
        return None
    if isinstance(verdict, HookArgsGrant):
        return verdict
    return HookArgsGrant(True, f"granted: {verdict} verified")


def resolve_hook_args_grant(owner: str) -> HookArgsGrant | None:
    """Decide whether ``owner``'s hooks may read argument/result views.

    Blocking (reads the operator config and the trust store, hashes the
    plugin tree); call it off the event loop.

    Args:
        owner: The plugin name a hook registered under.

    Returns:
        A definitive :class:`HookArgsGrant` naming the condition that
        decided, or ``None`` while it cannot be decided (no lookup, unknown
        plugin, a lookup or check that failed, an unreadable operator config).
    """
    subject = _subject_for(owner)
    if subject is None:
        return None
    if not subject.system:
        return HookArgsGrant(False, "the plugin is not a system plugin")
    if ARGS_CAPABILITY not in subject.tool_hooks:
        return HookArgsGrant(
            False, "the manifest does not declare permissions.tool_hooks: [args]"
        )
    if not subject.integrity_sha256:
        return HookArgsGrant(
            False, "the manifest has no content hash (integrity_sha256)"
        )
    if subject.directory is None:
        return HookArgsGrant(False, "the plugin directory is unknown")
    operator = _operator_granted(owner)
    if operator is None:
        return None
    if not operator:
        return HookArgsGrant(
            False,
            f"configs/plugins.yaml does not grant {OPERATOR_GRANT} under a block "
            "named exactly as the plugin",
        )
    return _verified(subject)


def is_hook_args_granted(owner: str) -> bool:
    """Whether ``owner``'s hooks may read views right now (blocking).

    Args:
        owner: The plugin name.

    Returns:
        True only when every condition holds; an undecided answer is False.
    """
    grant = resolve_hook_args_grant(owner)
    return grant is not None and grant.granted


def _defining_code(hook: Any) -> types.CodeType | None:
    """The code object that runs when ``hook`` is called, read literally.

    Only a real function, a bound method of one, or the ``__call__`` *function*
    a class defines count: a ``__code__`` or ``__func__`` attribute set on a
    class or instance is data, not what runs. ``__wrapped__`` and
    ``functools.partial`` are not followed: the wrapper is what runs.
    """
    if isinstance(hook, types.FunctionType):
        return hook.__code__
    if isinstance(hook, types.MethodType):
        func = hook.__func__
        return func.__code__ if isinstance(func, types.FunctionType) else None
    for klass in type(hook).__mro__:
        if "__call__" in vars(klass):
            call = vars(klass)["__call__"]
            return call.__code__ if isinstance(call, types.FunctionType) else None
    return None


def hook_defined_by(owner: str, hook: Any) -> bool:
    """Whether ``hook`` is code from ``owner``'s plugin directory.

    A registration names its owner itself; this binds the claim to the code,
    so a hook defined elsewhere cannot borrow another plugin's grant by
    naming it. Defence in depth, not containment: code in the same process
    can compile a code object with any file name.

    Args:
        owner: The plugin name the hook registered under.
        hook: The registered callable.

    Returns:
        True when the hook's defining file lies inside the owner's directory.
    """
    subject = _subject_for(owner)
    if subject is None or subject.directory is None:
        return False
    code = _defining_code(hook)
    if code is None or not code.co_filename:
        return False
    try:
        return (
            Path(code.co_filename).resolve().is_relative_to(subject.directory.resolve())
        )
    except (OSError, ValueError):
        return False
