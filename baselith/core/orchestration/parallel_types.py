"""Data types of :mod:`baselith.core.orchestration.parallel`.

Split from that module (size cap), which re-exports every name here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any
from uuid import uuid4

__all__ = ["ExecutionPlan", "ToolCall", "ToolResult", "ToolStatus"]


class ToolStatus(Enum):
    """Execution status of a tool call."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass
class ToolCall:
    """Represents a tool invocation request."""

    id: str = field(default_factory=lambda: str(uuid4())[:8])
    tool_name: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)
    dependencies: list[str] = field(default_factory=list)
    """IDs of tool calls that must complete before this one."""

    status: ToolStatus = ToolStatus.PENDING
    timeout_seconds: float = 30.0


@dataclass
class ToolResult:
    """Result of a tool execution.

    ``result`` and ``error`` are what the tool said, as it said it, for the code
    that asked. For a prompt, use :meth:`for_prompt`.
    """

    call_id: str
    tool_name: str
    success: bool
    result: Any = None
    error: str | None = None
    execution_time_ms: float = 0.0

    def for_prompt(self) -> str:
        """This result as text a model may read: a failure named, all sealed."""
        from baselith.core.orchestration.tool_output import (
            sanitize_tool_output,
            truncate_tool_output,
            wrap_untrusted,
        )

        said = self.result if self.success else self.error
        text = sanitize_tool_output(
            truncate_tool_output(str(said)), source=self.tool_name
        )
        sealed = wrap_untrusted(text, source=self.tool_name)
        return sealed if self.success else f"Error:\n{sealed}"


@dataclass
class ExecutionPlan:
    """Execution plan with parallelization analysis."""

    calls: list[ToolCall]
    parallel_groups: list[list[str]]
    """Groups of tool call IDs that can run in parallel."""

    total_estimated_latency_ms: float = 0.0
    parallelization_factor: float = 1.0
