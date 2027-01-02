"""The controls an inbound ``tools/call`` passes before its handler runs.

The same chokepoint as a tool an agent calls
(:mod:`baselith.core.orchestration.governed_call`): hooks, the server's autonomy
level, rate limit and audit. The server used to check the autonomy level alone,
so a hook that vetoed a tool inside an agent never saw the same tool called from
outside, and the call left no audit record.

Two controls have nothing to read here. There is no run to deduplicate against,
so no ledger: the client decides whether to send a call again, and is told when
the outcome of one is unknown. And a tool is checked against no plugin's
``permissions.tools``, which says what a plugin may *call*, not what it offers.

``resources/read`` and ``prompts/get`` return data and are not gated.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.orchestration.governed_call import ToolCallRecord

logger = get_logger(__name__)

__all__ = ["ToolGovernanceMixin"]


class ToolGovernanceMixin:
    """Gates inbound tool calls."""

    info: Any
    config: Any
    _autonomy_policy: Any

    @contextmanager
    def _inbound_run(self) -> Iterator[None]:
        """What one call from outside runs under: a policy, and its caps if any."""
        from baselith.core.orchestration.budget_context import standalone_budget
        from baselith.core.orchestration.run_policy_scope import RunPolicyScope

        with RunPolicyScope(), standalone_budget(None):
            yield

    async def _gate_tool_call(
        self, tool: Any, arguments: dict[str, Any]
    ) -> tuple[ToolCallRecord, dict[str, Any]]:
        """Put one call through the gate.

        Args:
            tool: The registered tool.
            arguments: What the client sent, already validated.

        Returns:
            The record to run the call through, and the arguments to run with
            (redacted when a hook asked for it).

        Raises:
            Exception: Whatever control refused the call. The framework's own
                refusals are told to the client, anything else by its kind
                (:func:`~baselith.core.mcp.errors.internal_error_text`).
        """
        from baselith.core.orchestration.governed_call import ToolCallRecord, gate_call

        record = ToolCallRecord()
        category = getattr(tool, "category", "read_only")
        scope = getattr(tool, "required_scope", None)
        if not getattr(self.config, "mcp_governed_tool_calls", True):
            from baselith.core.orchestration.run_policy_gate import gate_applies

            # A run policy, or a scope, is not this setting's to turn off.
            if not gate_applies(scope):
                self._check_autonomy_only(tool.name, category)
                return record, arguments
        try:
            rewritten = await gate_call(
                self._gate_context(),
                tool.name,
                category,
                args=arguments,
                accepts_rewrite=True,
                record=record,
                required_scope=scope,
            )
        except Exception as exc:
            logger.warning(
                "mcp_tool_call_refused",
                tool_name=tool.name,
                category=category,
                error_type=type(exc).__name__,
                reason=str(exc),
            )
            raise
        if rewritten is None:
            return record, arguments
        if not isinstance(rewritten, dict):
            # Never fall back to the unredacted arguments.
            record.abandon("redacted arguments are not a mapping")
            raise PermissionError("redacted arguments are not a mapping")
        return record, rewritten

    def _gate_context(self) -> dict[str, Any]:
        from baselith.core.orchestration.budget_context import with_request_controls
        from baselith.core.orchestration.hook_identity import (
            ambient_tenant,
            resolve_hook_identity,
        )

        # A request of its own, unless it arrives from inside a run.
        _, run_id = resolve_hook_identity(None, None)
        return with_request_controls(
            {
                "tenant_id": ambient_tenant(),
                "autonomy_policy": self._autonomy_policy,
                "agent_id": f"mcp:{self.info.name}",
                "run_id": run_id or uuid.uuid4().hex,
            }
        )

    def _check_autonomy_only(self, tool_name: str, category: str) -> None:
        """What ``MCP_GOVERNED_TOOL_CALLS=false`` leaves: the autonomy level."""
        from baselith.core.orchestration.autonomy import ApprovalRequiredError

        policy = self._autonomy_policy
        if policy is not None and policy.requires_approval(category):
            raise ApprovalRequiredError(
                tool_name,
                category,
                f"autonomy level {policy.level.name}, and the MCP transport has "
                "no approval channel",
            )

    @staticmethod
    def _unknown_note(tool: Any, exc: BaseException) -> str:
        """What to add to a failure whose effect may have landed, or nothing."""
        from baselith.core.orchestration.governed_call import outcome_of_error
        from baselith.core.orchestration.tool_effects import OUTCOME_UNKNOWN_NOTE

        category = getattr(tool, "category", "read_only")
        lost = outcome_of_error(exc, category) == "unknown"
        return f" {OUTCOME_UNKNOWN_NOTE}" if lost else ""
