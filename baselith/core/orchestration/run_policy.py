"""What a run may do at most: one immutable value, which can only be narrowed.

A run is bounded in several places (the loop's caps, the autonomy level, the
tools it may call, what happens when a control cannot answer) and each was set
where it is used, so nothing could say what held for *this* run, and a part of it
(a nested agent, a plugin) could set its own. :class:`RunPolicy` is those bounds
together. It composes the types that already exist and adds no rule of its own:
every field is read at one of the points that enforce it
(:mod:`~baselith.core.orchestration.run_policy_gate`, ``LoopBudget``).

The one operation is :meth:`RunPolicy.narrow`. There is none that widens, which is
what makes a level below (tenant, plugin, agent) harmless by construction.

Where a policy comes from and how long it holds is
:mod:`~baselith.core.orchestration.run_policy_scope`. Stability: beta.
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import sys
from dataclasses import dataclass, replace
from typing import Any, Final

from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.orchestration.limits import (
    DEFAULT_BUDGET_USD,
    DEFAULT_MAX_ITERATIONS,
    DEFAULT_MAX_SECONDS,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MAX_TOOL_CALLS,
    LoopLimits,
)

__all__ = [
    "LOCKED",
    "MODERATION",
    "OPEN_LIMITS",
    "TENANT_BUDGET",
    "TOOL_LEDGER",
    "RunPolicy",
    "RunPolicyError",
]

#: The controls that can be told to stop the work when they cannot answer.
TOOL_LEDGER: Final = "tool_ledger"
MODERATION: Final = "moderation"
TENANT_BUDGET: Final = "tenant_budget"
_CONTROLS: Final = frozenset({TOOL_LEDGER, MODERATION, TENANT_BUDGET})

#: Caps that cap nothing: what :meth:`LoopLimits.narrow` leaves every value under.
OPEN_LIMITS: Final = LoopLimits(
    max_iterations=sys.maxsize,
    max_tool_calls=sys.maxsize,
    budget_usd=math.inf,
    max_tokens=None,
    max_seconds=None,
)

_LIMIT_FIELDS: Final = (
    "max_iterations",
    "max_tool_calls",
    "budget_usd",
    "max_tokens",
    "max_seconds",
)


class RunPolicyError(PermissionError):
    """The run's policy does not allow this.

    A ``PermissionError``, so it reaches the model and the caller like every other
    refusal, with its text: it is this framework's own and names no secret.
    """


@dataclass(frozen=True)
class RunPolicy:
    """The ceilings of a run. ``RunPolicy()`` sets none.

    Attributes:
        name: What people call it. Not part of what it allows, so not of
            :attr:`fingerprint` either.
        limits: The highest caps a budget of the run may have.
        autonomy: The highest autonomy level, or ``None`` for no ceiling.
        allowed_tools: The only tools that may run, or ``None`` for any. An
            empty set allows none.
        denied_tools: Tools that may not run.
        declared_tools_only: Refuse a tool whose author chose no category.
        plugin_permissions_enforced: Hold plugins to the permissions they
            declare, whatever ``BASELITH_PLUGIN_PERMISSIONS`` says.
        fail_closed: The controls that stop the work when they cannot answer
            (:data:`TOOL_LEDGER`, :data:`MODERATION`, :data:`TENANT_BUDGET`).
        strict: A wider value from a level below is an error, not a warning.
    """

    name: str = "custom"
    limits: LoopLimits = OPEN_LIMITS
    autonomy: AutonomyPolicy | None = None
    allowed_tools: frozenset[str] | None = None
    denied_tools: frozenset[str] = frozenset()
    declared_tools_only: bool = False
    plugin_permissions_enforced: bool = False
    fail_closed: frozenset[str] = frozenset()
    strict: bool = False

    def __post_init__(self) -> None:
        for name in _LIMIT_FIELDS:
            value = getattr(self.limits, name)
            if value is not None and not value >= 0:  # a NaN is not
                raise ValueError(f"{name} must be a number, not below zero")
        unknown = self.fail_closed - _CONTROLS
        if unknown:
            raise ValueError(
                f"unknown control {sorted(unknown)}; expected {sorted(_CONTROLS)}"
            )

    def narrow(self, other: RunPolicy) -> RunPolicy:
        """What both allow: the stricter of each field, under this one's name."""
        return _narrow(self, other)

    def wider_fields(self, other: RunPolicy) -> tuple[str, ...]:
        """The fields ``other`` sets to more than this policy allows.

        A field it leaves open says nothing, and is not wider.
        """
        ceiling, asked = self.limits, other.limits
        wider = [
            name
            for name in _LIMIT_FIELDS
            if getattr(asked, name) != getattr(OPEN_LIMITS, name)
            and _above(getattr(asked, name), getattr(ceiling, name))
        ]
        if (
            self.autonomy is not None
            and other.autonomy is not None
            and other.autonomy.level > self.autonomy.level
        ):
            wider.append("autonomy")
        if other.allowed_tools is not None:
            tools = other.allowed_tools - other.denied_tools
            if tools & self.denied_tools or not (
                self.allowed_tools is None or tools <= self.allowed_tools
            ):
                wider.append("allowed_tools")
        return tuple(wider)

    def without_limits(self) -> RunPolicy:
        """The same policy with no cap on the loop."""
        return replace(self, limits=OPEN_LIMITS)

    @property
    def caps_loop(self) -> bool:
        """Whether it puts a ceiling on any cap of the loop."""
        return self.limits != OPEN_LIMITS

    @property
    def restricts_tools(self) -> bool:
        """Whether a tool call has anything to answer to."""
        return (
            self.allowed_tools is not None
            or bool(self.denied_tools)
            or self.declared_tools_only
            or self.plugin_permissions_enforced
            or self.autonomy is not None
            or self.caps_loop
        )

    @property
    def fingerprint(self) -> str:
        """A short digest of what the policy allows, the same wherever it is read.

        It tells two policies apart in the audit trail; it signs nothing.
        """
        return _fingerprint(self)

    def to_dict(self) -> dict[str, Any]:
        """The policy as JSON; a cap that caps nothing is ``None``."""
        return {
            "name": self.name,
            "limits": {name: _cap(self.limits, name) for name in _LIMIT_FIELDS},
            "autonomy": self.autonomy.level.name.lower() if self.autonomy else None,
            "allowed_tools": (
                None if self.allowed_tools is None else sorted(self.allowed_tools)
            ),
            "denied_tools": sorted(self.denied_tools),
            "declared_tools_only": self.declared_tools_only,
            "plugin_permissions_enforced": self.plugin_permissions_enforced,
            "fail_closed": sorted(self.fail_closed),
            "strict": self.strict,
        }

    def to_record(self) -> dict[str, Any]:
        """What is stored and sent: the fields that set something, and a checksum.

        Only those, so a release that adds a field writes what an older worker
        still reads, unless the field is in use, and then it must not.
        """
        return {"name": self.name, **_set_fields(self), "checksum": self.fingerprint}

    @classmethod
    def from_record(cls, record: object) -> RunPolicy:
        """Read a stored record back.

        Raises:
            ValueError: It is not what :meth:`to_record` wrote.
        """
        try:
            policy = cls._parse(record)
            if record == policy.to_record():
                return policy
        except (TypeError, KeyError, AttributeError, OverflowError) as exc:
            raise ValueError("unreadable run policy record") from exc
        raise ValueError("run policy record does not match its checksum")

    @classmethod
    def _parse(cls, record: Any) -> RunPolicy:
        level = record.get("autonomy")
        allowed = record.get("allowed_tools")
        return cls(
            name=record["name"],
            limits=replace(OPEN_LIMITS, **record.get("limits", {})),
            autonomy=None
            if level is None
            else AutonomyPolicy(level=AutonomyLevel[level.upper()]),
            allowed_tools=None if allowed is None else frozenset(allowed),
            denied_tools=frozenset(record.get("denied_tools", ())),
            declared_tools_only=record.get("declared_tools_only", False),
            plugin_permissions_enforced=record.get(
                "plugin_permissions_enforced", False
            ),
            fail_closed=frozenset(record.get("fail_closed", ())),
            strict=record.get("strict", False),
        )


def _cap(limits: LoopLimits, name: str) -> float | None:
    """One cap as JSON, of one type: 10 and 10.0 are one policy, and one digest."""
    value = getattr(limits, name)
    if value == getattr(OPEN_LIMITS, name):
        return None
    return float(value) if name in ("budget_usd", "max_seconds") else int(value)


def _set_fields(policy: RunPolicy) -> dict[str, Any]:
    """The fields of ``policy`` that restrict something, as JSON."""
    allows = policy.to_dict()
    del allows["name"]
    limits = {k: v for k, v in allows.pop("limits").items() if v is not None}
    # ``None``, ``False`` and an empty list restrict nothing, except an empty
    # ``allowed_tools``, which allows none.
    fields = {k: v for k, v in allows.items() if v or k == "allowed_tools"}
    if fields.get("allowed_tools") is None:
        fields.pop("allowed_tools", None)
    return {**({"limits": limits} if limits else {}), **fields}


def _above(value: float | None, ceiling: float | None) -> bool:
    if ceiling is None:
        return False
    return value is None or not value <= ceiling


def _meet(
    one: frozenset[str] | None, other: frozenset[str] | None
) -> frozenset[str] | None:
    if one is None or other is None:
        return other if one is None else one
    return one & other


@functools.lru_cache(maxsize=512)  # asked on every guarded call
def _narrow(policy: RunPolicy, other: RunPolicy) -> RunPolicy:
    autonomy = policy.autonomy or other.autonomy
    if policy.autonomy is not None and other.autonomy is not None:
        autonomy = policy.autonomy.narrow(other.autonomy)
    return RunPolicy(
        name=policy.name,
        limits=policy.limits.narrow(other.limits),
        autonomy=autonomy,
        allowed_tools=_meet(policy.allowed_tools, other.allowed_tools),
        denied_tools=policy.denied_tools | other.denied_tools,
        declared_tools_only=policy.declared_tools_only or other.declared_tools_only,
        plugin_permissions_enforced=policy.plugin_permissions_enforced
        or other.plugin_permissions_enforced,
        fail_closed=policy.fail_closed | other.fail_closed,
        strict=policy.strict or other.strict,
    )


@functools.lru_cache(maxsize=512)
def _fingerprint(policy: RunPolicy) -> str:
    canonical = json.dumps(_set_fields(policy), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


#: What holds when the policy cannot be known: nothing that acts.
LOCKED: Final = RunPolicy(
    name="locked",
    limits=LoopLimits(
        max_iterations=DEFAULT_MAX_ITERATIONS,
        max_tool_calls=DEFAULT_MAX_TOOL_CALLS,
        budget_usd=DEFAULT_BUDGET_USD,
        max_tokens=DEFAULT_MAX_TOKENS,
        max_seconds=DEFAULT_MAX_SECONDS,
    ),
    autonomy=AutonomyPolicy(level=AutonomyLevel.SUPERVISED),
    allowed_tools=frozenset(),
    declared_tools_only=True,
    plugin_permissions_enforced=True,
    fail_closed=_CONTROLS,
)
