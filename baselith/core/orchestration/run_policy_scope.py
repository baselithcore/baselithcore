"""Where a run's policy comes from, and how long it holds.

Four levels, each of which can only narrow the one before it:

1. the **deployment**: ``ORCHESTRATOR_RUN_PROFILE`` and the settings beside it;
2. the **tenant**: what :func:`set_run_policy_resolver` answers for it;
3. the **plugin** at work: the ``runtime:`` block of its manifest;
4. whoever builds a budget or an agent by hand.

The first two are read once, when a run starts (:class:`RunPolicyScope`, entered by
the orchestrator, a queued job, a workflow and an inbound MCP call), and hold for
everything the run calls. The third follows the plugin bound at the moment of the
call. Outside any run the same levels are read when they are needed.

What was asked for and not granted is logged once; in a strict deployment it is a
:class:`~baselith.core.orchestration.run_policy.RunPolicyError`. A policy that
cannot be known is :data:`~baselith.core.orchestration.run_policy.LOCKED`.
"""

from __future__ import annotations

import contextvars
import functools
from collections.abc import Callable
from typing import Any, Final

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.orchestration.limits import LoopLimits
from baselith.core.orchestration.run_policy import (
    LOCKED,
    MODERATION,
    TENANT_BUDGET,
    TOOL_LEDGER,
    RunPolicy,
    RunPolicyError,
)

logger = get_logger(__name__)

__all__ = [
    "JOB_KEY",
    "POLICY_KEY",
    "RunPolicyResolver",
    "RunPolicyScope",
    "deployment_policy",
    "describe_run_policy",
    "effective_run_policy",
    "fails_closed",
    "narrow_autonomy",
    "narrow_limits",
    "policy_from_meta",
    "record_run_policy",
    "refuse_wider",
    "resume_run_policy",
    "run_policy_as_meta",
    "set_plugin_runtime_lookup",
    "set_run_policy_resolver",
]

#: Key of the policy in ``Checkpoint.inputs``. The leading underscore keeps it out
#: of the generic capture and restore of request inputs.
POLICY_KEY: Final = "_run_policy"
#: Key of the policy in a job's metadata.
JOB_KEY: Final = "run_policy"

#: From a tenant id to the policy that narrows the deployment's for it. ``None``
#: adds nothing. Called when a run starts: read a cache, not a database.
RunPolicyResolver = Callable[[str], RunPolicy | None]

_bound: contextvars.ContextVar[RunPolicy | None] = contextvars.ContextVar(
    "baselith_run_policy", default=None
)
_resolver: RunPolicyResolver | None = None
_plugin_runtime: RunPolicyResolver | None = None

_MAX_REPORTED: Final = 1000
_reported: set[tuple[str, tuple[str, ...]]] = set()


def set_run_policy_resolver(resolver: RunPolicyResolver | None) -> None:
    """Install the per-tenant policy, in every process that runs work.

    Args:
        resolver: Takes a tenant id. ``None`` removes the one installed.
    """
    global _resolver
    _resolver = resolver


def set_plugin_runtime_lookup(lookup: RunPolicyResolver | None) -> None:
    """Install the lookup from a plugin's name to its ``runtime:`` block."""
    global _plugin_runtime
    _plugin_runtime = lookup


def deployment_policy() -> RunPolicy:
    """The policy the deployment's settings describe; ``LOCKED`` if unreadable."""
    try:
        from baselith.core.config.orchestration import get_orchestration_config

        config: Any = get_orchestration_config()
        profile = getattr(config, "run_profile", "default")
        if not isinstance(profile, str):
            profile = "default"  # a test double of the settings
        closed = frozenset(
            control
            for control, setting in (
                (TOOL_LEDGER, "tool_ledger_on_error"),
                (MODERATION, "moderation_on_error"),
                (TENANT_BUDGET, "tenant_budget_on_error"),
            )
            if getattr(config, setting, "open") == "closed"
        )
        strict = getattr(config, "run_policy_strict", False) is True
        if profile == "default":
            return _open_deployment(closed, strict)
        secure = profile == "enterprise-secure"
        level = AutonomyLevel[config.autonomy_level.upper()]
        return RunPolicy(
            name=profile,
            limits=LoopLimits(
                max_iterations=config.loop_max_iterations,
                max_tool_calls=config.loop_max_tool_calls,
                budget_usd=config.loop_budget_usd,
                max_tokens=config.loop_max_tokens or None,
                max_seconds=config.loop_max_seconds or None,
            ),
            autonomy=AutonomyPolicy(level=level) if secure else None,
            declared_tools_only=secure,
            plugin_permissions_enforced=secure,
            fail_closed=closed,
            strict=strict,
        )
    except Exception as exc:
        logger.error(
            "run_policy_settings_unreadable", extra={"error": type(exc).__name__}
        )
        return LOCKED


@functools.lru_cache(maxsize=16)
def _open_deployment(closed: frozenset[str], strict: bool) -> RunPolicy:
    return RunPolicy(name="default", fail_closed=closed, strict=strict)


def _resolve() -> RunPolicy:
    """The deployment's policy, narrowed by the current tenant's."""
    policy = deployment_policy()
    if _resolver is None:
        return policy
    from baselith.core.context import get_tenant_or_default

    tenant = get_tenant_or_default()
    try:
        own = _resolver(tenant)
        if own is None:
            return policy
        if not isinstance(own, RunPolicy):
            raise TypeError(f"expected a RunPolicy, got {type(own).__name__}")
    except Exception as exc:
        logger.error(
            "run_policy_resolver_failed",
            extra={"tenant_id": tenant, "error": type(exc).__name__},
        )
        return policy.narrow(LOCKED)
    return _under(policy, own, f"tenant {tenant}")


def _under(policy: RunPolicy, lower: RunPolicy, source: str) -> RunPolicy:
    """``policy`` narrowed by a level below it, saying what was not granted."""
    wider = policy.wider_fields(lower)
    if wider:
        refuse_wider(policy, source, wider)
    return policy.narrow(lower)


def refuse_wider(policy: RunPolicy, source: str, fields: tuple[str, ...]) -> None:
    """Report values above the policy: an error when strict, else one warning.

    Raises:
        RunPolicyError: The policy is strict.
    """
    if policy.strict:
        raise RunPolicyError(
            f"{source} asks for more than the run policy '{policy.name}' allows: "
            f"{', '.join(fields)}"
        )
    _warn_wider(policy, source, fields)


def _warn_wider(policy: RunPolicy, source: str, fields: tuple[str, ...]) -> None:
    if _first_report(source, fields):
        logger.warning(
            "run_policy_wider_value_ignored",
            extra={"source": source, "fields": list(fields), "policy": policy.name},
        )


def _first_report(source: str, fields: tuple[str, ...]) -> bool:
    """Whether this was not said yet; true again once the memory of it is full."""
    key = (source, fields)
    if key in _reported:
        return False
    if len(_reported) < _MAX_REPORTED:
        _reported.add(key)
    return True


def effective_run_policy() -> RunPolicy:
    """The policy in force where this is called.

    Raises:
        RunPolicyError: A level below asks for more, and the policy is strict.
    """
    policy = _bound.get() or _resolve()
    if _plugin_runtime is None:
        return policy
    from baselith.core.context import get_current_plugin

    plugin = get_current_plugin()
    if not plugin:
        return policy
    try:
        own = _plugin_runtime(plugin)
    except Exception as exc:
        # As for a plugin's permissions: refused where they are enforced, said
        # elsewhere. The block only ever asks for less.
        if _first_report(f"plugin {plugin}", ("lookup",)):
            logger.warning(
                "plugin_runtime_lookup_failed",
                extra={"plugin": plugin, "error": type(exc).__name__},
            )
        enforced = policy.plugin_permissions_enforced or policy.strict
        return policy.narrow(LOCKED) if enforced else policy
    return policy if own is None else _under(policy, own, f"plugin {plugin}")


def describe_run_policy() -> tuple[str, str]:
    """``(name, fingerprint)`` of the policy in force, for a record. Never raises."""
    try:
        policy = effective_run_policy()
    except RunPolicyError:
        policy = _bound.get() or deployment_policy()
    return policy.name, policy.fingerprint


def fails_closed(control: str) -> bool:
    """Whether ``control`` stops the work when it cannot answer."""
    try:
        return control in effective_run_policy().fail_closed
    except RunPolicyError:
        return True  # strict, and misconfigured


def narrow_limits(limits: LoopLimits) -> LoopLimits:
    """``limits`` under the policy's: lowered where they are higher, never refused."""
    policy = effective_run_policy()
    if not policy.caps_loop:
        return limits
    narrowed = limits.narrow(policy.limits)
    if narrowed == limits:
        return limits
    lowered = tuple(
        name for name, value in vars(narrowed).items() if value != getattr(limits, name)
    )
    _warn_wider(policy, "loop limits", lowered)
    return narrowed


def narrow_autonomy(
    policy: AutonomyPolicy | None, *, source: str | None = None
) -> AutonomyPolicy | None:
    """``policy`` under the run policy's level, which applies where there is none.

    Args:
        policy: The policy someone chose, if anyone did.
        source: Who chose it, to report a level that is not granted.

    Raises:
        RunPolicyError: ``source`` asks for more, and the run policy is strict.
    """
    held = effective_run_policy()
    ceiling = held.autonomy
    if ceiling is None or policy is None:
        return policy if ceiling is None else ceiling
    if source is not None and policy.level > ceiling.level:
        refuse_wider(held, source, ("autonomy",))
    return policy.narrow(ceiling)


class RunPolicyScope:
    """Fixes the policy of one run, and releases exactly what it bound.

    Entered where a run starts. Inside another run it narrows that run's policy:
    a nested run is never looser than the one around it.

    Args:
        policy: Narrows the run further (what a queued job carries).
        lock: Where a strict deployment would refuse to start the run, start it
            locked instead: for a worker, whose queue outlives one bad job.
    """

    __slots__ = ("_lock", "_policy", "_token")

    def __init__(self, policy: RunPolicy | None = None, *, lock: bool = False) -> None:
        self._policy = policy
        self._lock = lock
        self._token: contextvars.Token[RunPolicy | None] | None = None

    def __enter__(self) -> RunPolicyScope:
        enclosing = _bound.get()
        try:
            own = _resolve()
        except RunPolicyError as exc:
            if not self._lock:
                raise
            logger.error("run_policy_refused_run_locked", extra={"error": str(exc)})
            own = LOCKED
        policy = own if enclosing is None else enclosing.narrow(own)
        if self._policy is not None:
            policy = policy.narrow(self._policy)
        self._token = _bound.set(policy)
        return self

    def release(self) -> None:
        """Restore what was bound before; a no-op the second time."""
        token, self._token = self._token, None
        if token is None:
            return
        try:
            _bound.reset(token)
        except ValueError:
            pass  # a stream closed from another context: the binding died with it

    def __exit__(self, *_exc: object) -> None:
        self.release()


def record_run_policy(inputs: dict[str, Any]) -> None:
    """Write the run's policy into a new checkpoint's ``inputs``."""
    inputs[POLICY_KEY] = (_bound.get() or _resolve()).to_record()


def resume_run_policy(inputs: dict[str, Any] | None) -> None:
    """Hold a resumed run to the policy it started under, until its scope ends.

    To its protections, not its caps: those are the deployment's of today, so an
    operator can let a run that spent them go on by raising them. A run from
    before policies were recorded keeps today's alone.
    """
    if inputs and POLICY_KEY in inputs:
        started_under = _read(inputs[POLICY_KEY], "checkpoint").without_limits()
        _bound.set((_bound.get() or _resolve()).narrow(started_under))


def run_policy_as_meta() -> dict[str, Any]:
    """The policy a job enqueued now must run under, for its metadata.

    Includes what the plugin at work narrows: the worker may not have its
    manifest. Never raises: a policy that cannot be written is the locked one.
    """
    try:
        return effective_run_policy().to_record()
    except Exception as exc:
        logger.warning("run_policy_not_carried", extra={"error": type(exc).__name__})
        return LOCKED.to_record()


def policy_from_meta(meta: dict[str, Any]) -> RunPolicy | None:
    """The policy a job carries, or ``None`` for one that carries none.

    It narrows the worker's own, which is what a job with no record runs under,
    so removing or rewriting the record gains nothing the worker does not allow.
    """
    return _read(meta[JOB_KEY], "job") if JOB_KEY in meta else None


def _read(record: object, where: str) -> RunPolicy:
    try:
        return RunPolicy.from_record(record)
    except ValueError as exc:
        logger.error(
            "run_policy_record_refused", extra={"where": where, "error": str(exc)}
        )
        return LOCKED
