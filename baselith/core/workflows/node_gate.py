"""The approval gate of the workflow nodes that act on the outside world.

TOOL, HTTP and CODE nodes do what a model's tool call does, so each call goes
through the same gate and leaves the same one audit record
(:mod:`baselith.core.orchestration.governed_call`), whoever started the run.

Two groups of controls are told apart. Hooks, plugin permissions, the rate limit
and the audit trail apply to every node, always: a hook that forbids a call
forbids it here too. *Approval* of an HTTP or CODE node, with the request's tool
contract and tool-call budget, is **opt-in**: it applies only where
``WORKFLOWS_AUTONOMY_LEVEL`` is set, so a deployment that never sets it is not
asked to approve, or to list in a contract, nodes it never had to.

Categories are derived from what the node *does*, never from its configuration:
a definition can be uploaded through the API, and one that declared its own HTTP
write ``read_only`` would have decided its own approval.

* HTTP with ``GET`` / ``HEAD`` / ``OPTIONS``: ``read_only``. It still passes the
  chokepoint, so hooks, the audit trail and the rate limit see it; the autonomy
  matrix never holds it.
* HTTP with any other method: ``external_side_effect``.
* CODE: ``mutating``, the category the Tree-of-Thoughts executor gives the same
  sandbox (the container has no network and a read-only root, so what the code
  changes is the sandbox's own scratch space); ``external_side_effect`` when the
  deployment has opted the sandbox into networking, because the code can then
  reach out.

What the reviewer reads is the node's own call, with the arguments the node
would run with: the preview masks values by name (``authorization``,
``password``, ``api_key``...) and says when it cut something. A credential the
operator configured is named, never shown.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

from .builder import NodeType, WorkflowNode

if TYPE_CHECKING:
    from baselith.core.orchestration.governed_call import ToolCallRecord

    from .executor import ExecutionContext

__all__ = [
    "HTTP_TOOL_NAME",
    "CODE_TOOL_NAME",
    "IDEMPOTENT_HTTP_METHODS",
    "SAFE_HTTP_METHODS",
    "call_context",
    "gate_active",
    "gate_code_call",
    "gate_http_call",
    "http_category",
    "new_call_record",
    "node_category",
    "tool_category",
]

#: Names the chokepoint (hooks, audit, approval requests) knows these nodes by.
HTTP_TOOL_NAME: Final = "workflow_http"
CODE_TOOL_NAME: Final = "workflow_code"

#: What an HTTP or CODE node answers to only with ``WORKFLOWS_AUTONOMY_LEVEL`` set.
_OPT_IN_CONTROLS: Final = ("autonomy_policy", "contract_validator", "loop_budget")

#: HTTP methods that only read.
SAFE_HTTP_METHODS: Final = frozenset({"GET", "HEAD", "OPTIONS"})

#: HTTP methods that write, and may be sent again: they name a state, not an act.
IDEMPOTENT_HTTP_METHODS: Final = frozenset({"PUT", "DELETE"})


def tool_category(node: WorkflowNode) -> str:
    """The autonomy category of a TOOL node: its declared one, else ``destructive``.

    An undeclared or unrecognised value is the most restrictive category, the
    stance the Agent and ReAct loops take for an undeclared tool.
    """
    from baselith.core.orchestration._categories import UNDECLARED_DESTRUCTIVE
    from baselith.core.orchestration.autonomy import ALL_CATEGORIES

    declared = node.config.get("category")
    return str(declared) if declared in ALL_CATEGORIES else UNDECLARED_DESTRUCTIVE


def http_category(method: str) -> str:
    """The autonomy category of an HTTP call with ``method``."""
    from baselith.core.orchestration.autonomy import EXTERNAL_SIDE_EFFECT, READ_ONLY

    return READ_ONLY if method.upper() in SAFE_HTTP_METHODS else EXTERNAL_SIDE_EFFECT


def _code_category() -> str:
    from baselith.core.config.sandbox import get_sandbox_config
    from baselith.core.orchestration.autonomy import EXTERNAL_SIDE_EFFECT, MUTATING

    return EXTERNAL_SIDE_EFFECT if get_sandbox_config().enable_network else MUTATING


def node_category(node: WorkflowNode) -> str | None:
    """The category ``node`` is gated under, or ``None`` for a node that is not.

    Used to decide ahead of a run whether any node could ask for approval (a run
    that could needs a durable checkpoint to pause on).
    """
    if node.type is NodeType.TOOL:
        return tool_category(node)
    if node.type is NodeType.HTTP:
        return http_category(str(node.config.get("method", "GET")))
    if node.type is NodeType.CODE:
        return _code_category()
    return None


def new_call_record() -> ToolCallRecord:
    """An empty audit record for one node call (orchestration imported lazily)."""
    from baselith.core.orchestration.governed_call import ToolCallRecord

    return ToolCallRecord()


def call_context(context: ExecutionContext) -> dict[str, Any]:
    """The gate context of a node's call: the run's own, and who is calling.

    A run without one (a standalone executor, a catalog run with approval off)
    still answers to the request it is nested in, and its calls still carry the
    tenant, the run and the workflow.
    """
    from baselith.core.orchestration.budget_context import with_request_controls
    from baselith.core.orchestration.hook_identity import ambient_tenant

    checkpoint = context.__dict__.get("_checkpoint")
    return with_request_controls(
        {
            "tenant_id": ambient_tenant(),
            "run_id": getattr(checkpoint, "run_id", None),
            "agent_id": f"workflow:{context.workflow_id}",
            **(context.gate_context or {}),
        }
    )


def gate_active(context: ExecutionContext) -> Mapping[str, Any] | None:
    """The gate context an HTTP or CODE node needs approval under, or ``None``.

    Both halves must hold: the run carries a gate context (the catalog runtime
    builds one, and the orchestrator's flow handler passes the request's), and
    the operator set ``WORKFLOWS_AUTONOMY_LEVEL``. Without the second, an
    orchestrated workflow with an HTTP node would start asking for approval
    where it never did.
    """
    gate = context.gate_context
    if not gate:
        return None
    from baselith.core.config.workflows import get_workflows_config

    if not get_workflows_config().autonomy_level.strip():
        return None
    return gate


async def _through_chokepoint(
    context: ExecutionContext,
    name: str,
    category: str,
    args: dict[str, Any],
    record: ToolCallRecord | None,
) -> dict[str, Any]:
    """Run ``args`` through the chokepoint; the arguments to act with.

    The approval is asked at the run's own checkpoint (the item's or the
    subgraph's scope inside a nested run), so a decision recorded for one visit
    never covers another. A refusal raises and fails the node; an
    ``ApprovalPendingError`` keeps its durable-pause meaning in the executor.

    Raises:
        PermissionError: A pre-hook's redaction came back in a shape the node
            cannot act on (never falls back to the unredacted arguments).
    """
    from baselith.core.orchestration.governed_call import gate_call

    gate = call_context(context)
    if gate_active(context) is None:
        for key in _OPT_IN_CONTROLS:
            gate.pop(key, None)
    checkpoint = context.__dict__.get("_checkpoint")
    if checkpoint is not None:
        gate["checkpoint"] = checkpoint
    rewritten = await gate_call(
        gate, name, category, args=args, accepts_rewrite=True, record=record
    )
    if rewritten is None:
        return args
    if not isinstance(rewritten, dict):
        raise PermissionError(f"{name}: redacted arguments are not a mapping")
    return rewritten


def _text(rewritten: Mapping[str, Any], key: str, node_id: str) -> str:
    value = rewritten.get(key)
    if not isinstance(value, str):
        raise PermissionError(f"node {node_id!r}: redacted {key} is not text")
    return value


async def gate_http_call(
    context: ExecutionContext,
    node: WorkflowNode,
    *,
    method: str,
    url: str,
    headers: dict[str, str],
    request: dict[str, Any],
    credential: str | None,
    record: ToolCallRecord | None = None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """Gate one HTTP node call; return the ``(url, headers, request)`` to send.

    ``request`` is the ``httpx`` keyword set the node built (``params``, and
    ``json`` or ``content``).

    Args:
        context: The node's execution context.
        node: The HTTP node.
        method: Upper-case HTTP method.
        url: The rendered URL.
        headers: The rendered, cleaned headers of the definition (the
            operator's credential headers are not among them and are never
            shown to a reviewer).
        request: ``params`` plus ``json`` or ``content``.
        credential: Name of the operator credential the node uses, if any.
        record: Holds the call's audit record; the node sends through it.

    Returns:
        The values to send: the input ones, or the copies a pre-hook had
        redacted.

    Raises:
        PermissionError: A redaction could not be applied.
        ApprovalRequiredError: Approval is needed and was denied or has no
            channel.
        ApprovalPendingError: The run is paused for a reviewer.
    """
    args: dict[str, Any] = {
        "method": method,
        "url": url,
        "headers": headers,
        "query": request.get("params") or {},
    }
    if "json" in request:
        args["json"] = request["json"]
    if "content" in request:
        args["body"] = request["content"].decode("utf-8", errors="replace")
    if credential:
        # Named for the reviewer: a key spelled ``credential`` is masked by name
        # in the preview, and which of the operator's credentials a call is
        # sent under is exactly what they need to read.
        args["sends_as"] = credential
    final = await _through_chokepoint(
        context, HTTP_TOOL_NAME, http_category(method), args, record
    )
    if final is args:
        return url, headers, request
    sent = dict(request)
    sent["params"] = final.get("query") or {}
    if "json" in request:
        sent["json"] = final.get("json")
    if "content" in request:
        sent["content"] = _text(final, "body", node.id).encode("utf-8")
    new_headers = final.get("headers")
    if not isinstance(new_headers, dict):
        raise PermissionError(f"node {node.id!r}: redacted headers are not a mapping")
    return _text(final, "url", node.id), new_headers, sent


async def gate_code_call(
    context: ExecutionContext,
    node: WorkflowNode,
    *,
    code: str,
    inputs: dict[str, Any],
    record: ToolCallRecord | None = None,
) -> tuple[str, dict[str, Any]]:
    """Gate one CODE node run; return the ``(code, inputs)`` to run.

    Args:
        context: The node's execution context.
        node: The CODE node.
        code: The snippet.
        inputs: The values handed to it.
        record: Holds the call's audit record; the node runs through it.

    Raises:
        PermissionError: A redaction could not be applied.
        ApprovalRequiredError: Approval is needed and was denied or has no
            channel.
        ApprovalPendingError: The run is paused for a reviewer.
    """
    args: dict[str, Any] = {"language": "python", "code": code, "inputs": inputs}
    final = await _through_chokepoint(
        context, CODE_TOOL_NAME, _code_category(), args, record
    )
    if final is args:
        return code, inputs
    new_inputs = final.get("inputs")
    if not isinstance(new_inputs, dict):
        raise PermissionError(f"node {node.id!r}: redacted inputs are not a mapping")
    return _text(final, "code", node.id), new_inputs
