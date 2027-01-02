"""Settings, policies and resets shared by the run policy suites."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from baselith.core.config.orchestration import OrchestrationConfig
from baselith.core.config.overrides import override_config
from baselith.core.orchestration import run_policy_scope
from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.orchestration.run_policy import RunPolicy
from baselith.core.orchestration.run_policy_scope import RunPolicyScope

SUPERVISED = AutonomyPolicy(level=AutonomyLevel.SUPERVISED)
SEMI = AutonomyPolicy(level=AutonomyLevel.SEMI_AUTONOMOUS)
FULL = AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS)
SECURE = "enterprise-secure"


@contextmanager
def deployment(profile: str = "default", **settings: Any) -> Iterator[None]:
    """Run under these ``ORCHESTRATOR_*`` settings."""
    config = OrchestrationConfig(run_profile=profile, **settings)  # type: ignore[arg-type]
    with override_config(config):
        yield


@contextmanager
def run_under(policy: RunPolicy) -> Iterator[None]:
    """A run started under ``policy``."""
    with RunPolicyScope(policy):
        yield


@contextmanager
def clean_levels() -> Iterator[None]:
    """No tenant or plugin level, and nothing reported yet."""
    saved = run_policy_scope._resolver, run_policy_scope._plugin_runtime
    reported = set(run_policy_scope._reported)
    run_policy_scope._reported.clear()
    run_policy_scope.set_run_policy_resolver(None)
    run_policy_scope.set_plugin_runtime_lookup(None)
    try:
        yield
    finally:
        run_policy_scope.set_run_policy_resolver(saved[0])
        run_policy_scope.set_plugin_runtime_lookup(saved[1])
        run_policy_scope._reported.clear()
        run_policy_scope._reported.update(reported)
