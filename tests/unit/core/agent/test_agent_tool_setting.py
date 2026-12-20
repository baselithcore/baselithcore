"""``ORCHESTRATOR_AGENT_TOOL_MAX_DEPTH``: the deployment ceiling on nested agents."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from baselith.core.config.orchestration import OrchestrationConfig

pytestmark = pytest.mark.unit


def test_the_default_allows_three_levels(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ORCHESTRATOR_AGENT_TOOL_MAX_DEPTH", raising=False)

    assert OrchestrationConfig().agent_tool_max_depth == 3


def test_an_operator_can_lower_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORCHESTRATOR_AGENT_TOOL_MAX_DEPTH", "1")

    assert OrchestrationConfig().agent_tool_max_depth == 1


def test_zero_is_refused_because_it_would_disable_the_tool_silently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORCHESTRATOR_AGENT_TOOL_MAX_DEPTH", "0")

    with pytest.raises(ValidationError):
        OrchestrationConfig()
