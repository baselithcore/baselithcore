"""``tools/list`` and ``tools/call`` handlers.

Tools are the model-facing primitive, so this is where the protocol's
error taxonomy matters most: input-validation failures and handler exceptions
are *tool execution errors* the model can act on, while unknown tools and
malformed envelopes are protocol errors it cannot. A handler that needs the
user or the client's model to supply something raises
:class:`~baselith.core.mcp.mrtr.InputRequired` and the call becomes a multi round-trip
request instead of failing.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import uuid
from typing import TYPE_CHECKING, Any

from baselith.core.mcp.errors import InvalidParams
from baselith.core.mcp.mrtr import (
    InputRequired,
    LegacyInputUnsupported,
    RoundTripMixin,
    input_responses,
    request_state,
)
from baselith.core.mcp.pagination import page_registry, with_cursor
from baselith.core.mcp.task_handlers import TaskHandlerMixin
from baselith.core.mcp.tool_governance import ToolGovernanceMixin
from baselith.core.mcp.tool_results import ToolResultMixin
from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.orchestration.governed_call import ToolCallRecord

logger = get_logger(__name__)

# Applied when the config object does not declare the setting (partial test
# doubles): the production default, never "no limit".
DEFAULT_TOOL_CALL_TIMEOUT_SECONDS = 60.0


class _DeadlineExceeded(Exception):
    """The server-side ``wait_for`` budget ran out.

    Private, and deliberately *not* a ``TimeoutError``: a tool that times out
    on its own (an upstream HTTP read, a lock acquisition) raises
    ``TimeoutError`` too, and it reaches the very same boundary. Telling an
    operator the server cut the call off after N seconds when it did not sends
    them hunting for a deadline that never fired.
    """


class _ToolRaisedTimeout(Exception):
    """A ``TimeoutError`` the *tool* raised, carried past the deadline check.

    Wrapping it is what makes the two cases distinguishable at the boundary;
    ``original`` is unwrapped again before anything is logged, so the log still
    names ``TimeoutError``.
    """

    def __init__(self, original: Exception) -> None:
        super().__init__(str(original))
        self.original = original


#: Per-process key of :func:`arguments_digest`; never persisted or logged.
_DIGEST_KEY = secrets.token_bytes(32)


def arguments_digest(arguments: dict[str, Any]) -> str:
    """A short, stable digest of a call's arguments, for correlation only.

    Tool arguments are caller data and routinely carry credentials, personal
    data and whole documents, so a log line may name *that* a call happened and
    whether two calls were identical, never what it was given. The first 12 hex
    digits of an HMAC-SHA-256 of the canonical (key-sorted) JSON rendering,
    keyed with a secret that exists only in this process, identify a call
    across log lines without revealing a value. The key matters: a bare hash of
    a short argument (a 6-digit code, a PIN) can be brute-forced from a log
    line in well under a second. The digest is therefore comparable within one
    process, not across restarts or replicas.

    Args:
        arguments: The ``arguments`` object of a ``tools/call`` request.

    Returns:
        12 lowercase hex characters. Never raises: an argument that cannot be
        rendered as JSON falls back to its ``repr`` before hashing.
    """
    try:
        rendered = json.dumps(arguments, sort_keys=True, default=str)
    except (TypeError, ValueError):
        rendered = repr(arguments)
    mac = hmac.new(_DIGEST_KEY, rendered.encode("utf-8", "replace"), hashlib.sha256)
    return mac.hexdigest()[:12]


def _tool_annotations(category: str) -> dict[str, Any]:
    """Derive MCP tool-behaviour annotations from the tool's autonomy category.

    Maps ``baselith.core.mcp.types.MCPTool.category`` (read_only | mutating | destructive
    | external_side_effect) to the 2025-06-18 annotation hints so clients can
    reason about a tool's side effects (e.g. auto-approve read-only, confirm
    destructive) without executing it.
    """
    read_only = category == "read_only"
    destructive = category in ("destructive", "external_side_effect")
    return {
        # A read-only tool does not modify its environment.
        "readOnlyHint": read_only,
        # Destructive tools may perform irreversible updates (only meaningful
        # when not read-only).
        "destructiveHint": destructive,
        # Reads are idempotent; writes are not assumed to be.
        "idempotentHint": read_only,
        # External side effects touch entities outside the local system.
        "openWorldHint": category == "external_side_effect",
    }


class ToolHandlerMixin(
    ToolGovernanceMixin, ToolResultMixin, RoundTripMixin, TaskHandlerMixin
):
    """Mixin serving the tools primitive."""

    info: Any
    config: Any
    _tools: dict[str, Any]
    _state_sealer: Any

    async def _handle_list_tools(self, params: dict[str, Any]) -> dict[str, Any]:
        """Handle tools/list request.

        Emits 2025-06-18 ``annotations`` (behavioural hints) derived from each
        tool's autonomy category so clients can gate side-effecting tools, plus
        ``outputSchema`` for tools that return structured content. Paginated
        through an opaque ``cursor``.
        """
        page, next_cursor = page_registry(self._tools, params, self.config)
        tools = []
        for tool in page:
            entry: dict[str, Any] = {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.input_schema,
                "annotations": _tool_annotations(
                    getattr(tool, "category", "read_only")
                ),
            }
            if tool.output_schema:
                entry["outputSchema"] = tool.output_schema
            if tool.icons:
                entry["icons"] = tool.icons
            tools.append(entry)
        return with_cursor({"tools": tools}, next_cursor)

    async def _handle_call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        """Handle tools/call request."""
        with self._inbound_run():
            return await self._call_requested_tool(params)

    async def _call_requested_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        """Validate, gate and run what a tools/call names."""
        tool_name = params.get("name", "")
        arguments = params.get("arguments", {})

        if tool_name not in self._tools:
            raise InvalidParams(f"Unknown tool: {tool_name}")

        tool = self._tools[tool_name]
        if tool.handler is None:
            raise InvalidParams(f"Tool {tool_name} has no handler")

        if not isinstance(arguments, dict):
            raise InvalidParams(
                f"Invalid arguments for tool {tool_name}: expected object"
            )

        # Prefer the validator compiled once at registration; fall back to a
        # one-off validate() for tools constructed without a cached validator.
        validator = getattr(tool, "validator", None)
        # SEP-1303 (2025-11-25): input-validation failures are *tool execution
        # errors* (isError: true) rather than JSON-RPC protocol errors, so the
        # calling model sees the message and can self-correct the arguments.
        schema = getattr(tool, "input_schema", None)
        if validator is not None:
            from jsonschema import ValidationError

            try:
                validator.validate(arguments)
            except ValidationError as exc:
                return self._tool_execution_error(
                    f"Invalid arguments for tool {tool_name}: {exc.message}"
                )
        elif isinstance(schema, dict) and schema:
            from jsonschema import ValidationError, validate

            try:
                validate(instance=arguments, schema=schema)
            except ValidationError as exc:
                return self._tool_execution_error(
                    f"Invalid arguments for tool {tool_name}: {exc.message}"
                )

        # Before a task is created: a refused call has no handle to poll. MCP
        # transports carry no human-approval channel, so a category that needs
        # approval is refused outright instead of executing unsupervised.
        record, run_arguments = await self._gate_tool_call(tool, arguments)

        # Names and counts, never values: the arguments are caller data, and
        # this line leaves the process (see ``arguments_digest``).
        logger.info(
            "mcp_tool_call",
            tool_name=tool_name,
            argument_count=len(arguments),
            arguments_digest=arguments_digest(arguments),
        )

        if tool.long_running and self.client_wants_tasks():
            # The client asked to be handed a durable handle rather than have
            # its connection held open for the duration.
            try:
                return await self._run_as_task(
                    self._task_runner(tool, arguments, (record, run_arguments)),
                    ttl_ms=getattr(self.config, "mcp_task_ttl_ms", 3_600_000),
                    poll_interval_ms=getattr(
                        self.config, "mcp_task_poll_interval_ms", 1000
                    ),
                )
            except Exception as exc:
                record.abandon(f"no task was started: {type(exc).__name__}")
                raise

        tokens = self._enter_round_trip(params, "tools/call")
        try:
            return await self._call_tool(tool, run_arguments, record)
        except InputRequired as exc:
            try:
                return self._input_required(exc, "tools/call")
            except LegacyInputUnsupported as legacy:
                # The revision the client speaks has no way to carry the ask.
                return self._tool_execution_error(str(legacy))
        finally:
            self._exit_round_trip(tokens)

    async def _call_tool(
        self, tool: Any, arguments: dict[str, Any], record: ToolCallRecord
    ) -> dict[str, Any]:
        """Run a gated call; its failures become an execution error result.

        Failures raised *by the tool* belong in the result, not in a JSON-RPC
        error: the model needs to see them to retry or route around them.

        Raises:
            InputRequired: The handler needs the client to supply something.
        """
        from baselith.core.orchestration.governed_call import note_outcome

        response: dict[str, Any] = {}

        async def call() -> Any:
            result = await self._run_handler(tool, arguments)
            response.update(self._format_tool_result(tool, result))
            if response["isError"]:
                note_outcome(False, "failed")
            return result

        try:
            await record.run(call, post=True)
        except InputRequired:
            raise
        except _DeadlineExceeded as exc:
            return self._timeout_error(tool, exc)
        except _ToolRaisedTimeout as exc:
            return self._opaque_failure(tool, exc.original)
        except Exception as exc:
            return self._opaque_failure(tool, exc)
        return response

    async def _run_handler(self, tool: Any, arguments: dict[str, Any]) -> Any:
        """Invoke a tool handler under the server-side deadline.

        Without a deadline a handler that never returns pins the request — and
        on HTTP the connection behind it — for the life of the process. The
        wait is cancelled rather than abandoned, so the handler's own cleanup
        runs.
        """
        timeout = float(
            getattr(
                self.config,
                "mcp_tool_call_timeout_seconds",
                DEFAULT_TOOL_CALL_TIMEOUT_SECONDS,
            )
            or 0
        )
        if timeout <= 0:
            return await tool.handler(**arguments)
        try:
            return await asyncio.wait_for(
                self._guarded(tool, arguments), timeout=timeout
            )
        except TimeoutError as exc:
            # Only ``wait_for`` can raise a bare TimeoutError here: the tool's
            # own is already wrapped by ``_guarded``.
            raise _DeadlineExceeded(str(timeout)) from exc

    @staticmethod
    async def _guarded(tool: Any, arguments: dict[str, Any]) -> Any:
        """Run the handler, keeping its own ``TimeoutError`` from looking like ours."""
        try:
            return await tool.handler(**arguments)
        except TimeoutError as exc:
            raise _ToolRaisedTimeout(exc) from exc

    def _timeout_error(self, tool: Any, exc: _DeadlineExceeded) -> dict[str, Any]:
        """A deadline breach, reported as an execution error the model can act on."""
        timeout = getattr(
            self.config,
            "mcp_tool_call_timeout_seconds",
            DEFAULT_TOOL_CALL_TIMEOUT_SECONDS,
        )
        logger.warning(
            "mcp_tool_call_timed_out", tool_name=tool.name, timeout_seconds=timeout
        )
        return self._tool_execution_error(
            f"Tool '{tool.name}' timed out after {timeout}s and was cancelled."
            f"{self._unknown_note(tool, exc)}"
        )

    def _opaque_failure(self, tool: Any, exc: Exception) -> dict[str, Any]:
        """Report a handler exception without handing its text to the model.

        An exception message names DSNs, filesystem paths and driver
        internals; ``tools/call`` results cross a trust boundary to an external
        client. The model gets a correlation id instead, and the log line that
        carries the full text carries the same id.
        """
        correlation_id = uuid.uuid4().hex[:12]
        logger.warning(
            "mcp_tool_execution_failed",
            tool_name=tool.name,
            correlation_id=correlation_id,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return self._tool_execution_error(
            f"Tool '{tool.name}' failed. Error id: {correlation_id}"
            f"{self._unknown_note(tool, exc)}"
        )

    def _task_runner(
        self,
        tool: Any,
        arguments: dict[str, Any],
        gated: tuple[ToolCallRecord, dict[str, Any]] | None = None,
    ) -> Any:
        """Build the coroutine a task drives, answers injected on each round.

        The answers arrive through ``tasks/update`` rather than a retried
        request, so they are bound here instead of by ``_enter_round_trip``.
        ``gated`` is what the request's own gate returned, for the first round; a
        later one runs the handler again, so it passes the gate again, as a
        retried request would.
        """
        first = [gated] if gated is not None else []

        async def run(answers: dict[str, Any]) -> dict[str, Any]:
            record, run_arguments = (
                first.pop() if first else await self._gate_tool_call(tool, arguments)
            )
            tokens = (input_responses.set(answers), request_state.set(None))
            try:
                return await self._call_tool(tool, run_arguments, record)
            finally:
                self._exit_round_trip(tokens)

        return run
