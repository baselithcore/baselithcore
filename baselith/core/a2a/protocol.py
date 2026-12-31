"""
Agent-to-Agent (A2A) Communication Protocol.

Defines the semantic handshake and messaging standards for inter-agent
collaboration. Enables decentralized swarms where autonomous entities
can discover, negotiate, and exchange structured knowledge and task
delegations over a standardized wire format.

Based on JSON-RPC 2.0 as per Google A2A specification.
"""

import re
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

# =============================================================================
# Message Type (Legacy)
# =============================================================================


class MessageType(str, Enum):
    """A2A message types (legacy)."""

    REQUEST = "request"
    RESPONSE = "response"
    NOTIFICATION = "notification"
    ERROR = "error"


# =============================================================================
# A2A Methods (Per Google A2A Spec)
# =============================================================================


class A2AMethod(str, Enum):
    """
    Standard A2A RPC methods per the A2A specification (0.3.0).

    Methods:
        MESSAGE_SEND: Send a message (sync request/response)
        MESSAGE_STREAM: Send a message with SSE streaming
        TASKS_GET: Get task status and results
        TASKS_CANCEL: Cancel a running task
        TASKS_RESUBSCRIBE: Resubscribe to task updates
        TASKS_PUSH_NOTIFICATION_CONFIG_SET: Set a push-notification config
        TASKS_PUSH_NOTIFICATION_CONFIG_GET: Read a push-notification config
        TASKS_PUSH_NOTIFICATION_CONFIG_LIST: List push-notification configs
        TASKS_PUSH_NOTIFICATION_CONFIG_DELETE: Delete a push-notification config

    The card advertises ``protocolVersion: 0.3.0``, where the
    push-notification methods live under ``tasks/pushNotificationConfig/*``
    and gained ``list``/``delete``. ``TASKS_PUSH_NOTIFICATION_SET`` and
    ``TASKS_PUSH_NOTIFICATION_GET`` keep the 0.2 wire names and are
    **deprecated**: the server still answers them so peers pinned to the older
    spelling keep working, but new code should use the ``…Config…`` members.
    """

    MESSAGE_SEND = "message/send"
    MESSAGE_STREAM = "message/stream"
    TASKS_GET = "tasks/get"
    TASKS_CANCEL = "tasks/cancel"
    TASKS_RESUBSCRIBE = "tasks/resubscribe"
    TASKS_PUSH_NOTIFICATION_CONFIG_SET = "tasks/pushNotificationConfig/set"
    TASKS_PUSH_NOTIFICATION_CONFIG_GET = "tasks/pushNotificationConfig/get"
    TASKS_PUSH_NOTIFICATION_CONFIG_LIST = "tasks/pushNotificationConfig/list"
    TASKS_PUSH_NOTIFICATION_CONFIG_DELETE = "tasks/pushNotificationConfig/delete"
    # Deprecated 0.2 spellings — accepted on the wire, not to be emitted.
    TASKS_PUSH_NOTIFICATION_SET = "tasks/pushNotification/set"
    TASKS_PUSH_NOTIFICATION_GET = "tasks/pushNotification/get"


#: Every spelling of the push-notification configuration methods this server
#: answers, current first. Kept beside the enum so the server and any peer
#: tooling agree on the accepted set instead of each listing its own.
PUSH_NOTIFICATION_METHODS: frozenset[str] = frozenset(
    {
        A2AMethod.TASKS_PUSH_NOTIFICATION_CONFIG_SET.value,
        A2AMethod.TASKS_PUSH_NOTIFICATION_CONFIG_GET.value,
        A2AMethod.TASKS_PUSH_NOTIFICATION_CONFIG_LIST.value,
        A2AMethod.TASKS_PUSH_NOTIFICATION_CONFIG_DELETE.value,
        A2AMethod.TASKS_PUSH_NOTIFICATION_SET.value,
        A2AMethod.TASKS_PUSH_NOTIFICATION_GET.value,
    }
)

#: The subset a peer should stop sending; answered, but logged once per call.
DEPRECATED_PUSH_NOTIFICATION_METHODS: frozenset[str] = frozenset(
    {
        A2AMethod.TASKS_PUSH_NOTIFICATION_SET.value,
        A2AMethod.TASKS_PUSH_NOTIFICATION_GET.value,
    }
)


# =============================================================================
# Error Codes
# =============================================================================


class ErrorCode:
    """
    Standard A2A error codes.

    Based on JSON-RPC 2.0 standard codes plus the A2A-specific codes of the
    0.3.0 specification (section 8.2). ``TIMEOUT`` and ``CAPABILITY_NOT_FOUND``
    are BaselithCore's own and sit outside the range the specification uses.
    """

    # JSON-RPC 2.0 standard errors
    PARSE_ERROR = -32700
    INVALID_REQUEST = -32600
    METHOD_NOT_FOUND = -32601
    INVALID_PARAMS = -32602
    INTERNAL_ERROR = -32603

    # A2A 0.3.0 specification errors (server error range: -32099 to -32000)
    AGENT_UNAVAILABLE = -32000
    TASK_NOT_FOUND = -32001
    TASK_NOT_CANCELABLE = -32002
    PUSH_NOTIFICATION_NOT_SUPPORTED = -32003
    UNSUPPORTED_OPERATION = -32004
    CONTENT_TYPE_NOT_SUPPORTED = -32005
    INVALID_AGENT_RESPONSE = -32006
    AUTHENTICATED_EXTENDED_CARD_NOT_CONFIGURED = -32007

    # BaselithCore-only, used by the in-process legacy wrapper. They used to be
    # -32001 / -32002, which are the specification's task-not-found and
    # task-not-cancelable.
    TIMEOUT = -32050
    CAPABILITY_NOT_FOUND = -32051


#: What BaselithCore servers put on the wire before the table above matched the
#: specification: ``(legacy code, pattern of the message sent with it, spec
#: code)``. Those servers numbered the A2A errors from -32003, so three of their
#: codes mean something else under the specification. The message is what tells
#: the two apart; a code is only reinterpreted when its message is one the older
#: server produced.
_LEGACY_BASELITH_ERRORS: tuple[tuple[int, re.Pattern[str], int], ...] = (
    (-32003, re.compile(r"^Task not found"), ErrorCode.TASK_NOT_FOUND),
    (
        -32004,
        re.compile(r"^Task .+ is already in terminal state"),
        ErrorCode.TASK_NOT_CANCELABLE,
    ),
    (
        -32007,
        re.compile(r"^Push notifications are not supported by this agent"),
        ErrorCode.PUSH_NOTIFICATION_NOT_SUPPORTED,
    ),
)


def canonical_error_code(code: int, message: str | None = None) -> int:
    """Return the A2A 0.3.0 code for an error a peer reported.

    A spec-conformant peer's code is returned unchanged. A code that an older
    BaselithCore server used for a *different* error (see
    ``_LEGACY_BASELITH_ERRORS``) is translated when ``message`` is the text that
    server sent with it, so a client can compare against :class:`ErrorCode`
    whichever generation of peer it talks to.

    Args:
        code: The ``error.code`` the peer sent.
        message: The ``error.message`` it sent with it, if any.

    Returns:
        The specification's code for the error.
    """
    if message:
        for legacy_code, pattern, spec_code in _LEGACY_BASELITH_ERRORS:
            if code == legacy_code and pattern.match(message):
                return spec_code
    return code


# =============================================================================
# JSON-RPC 2.0 Structures
# =============================================================================


@dataclass
class JSONRPCError:
    """
    JSON-RPC 2.0 Error object.

    Per spec: https://www.jsonrpc.org/specification#error_object
    """

    code: int
    message: str
    data: Any | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        result: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
        }
        if self.data is not None:
            result["data"] = self.data
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "JSONRPCError":
        """Deserialize from dictionary."""
        return cls(
            code=data["code"],
            message=data["message"],
            data=data.get("data"),
        )

    @property
    def canonical_code(self) -> int:
        """The A2A 0.3.0 code for this error, whichever generation of peer sent it.

        ``code`` stays the wire value; see :func:`canonical_error_code`.
        """
        return canonical_error_code(self.code, self.message)

    # Factory methods for common errors
    @classmethod
    def parse_error(cls, data: Any | None = None) -> "JSONRPCError":
        """Create parse error."""
        return cls(ErrorCode.PARSE_ERROR, "Parse error", data)

    @classmethod
    def invalid_request(cls, data: Any | None = None) -> "JSONRPCError":
        """Create invalid request error."""
        return cls(ErrorCode.INVALID_REQUEST, "Invalid Request", data)

    @classmethod
    def method_not_found(cls, method: str) -> "JSONRPCError":
        """Create method not found error."""
        return cls(ErrorCode.METHOD_NOT_FOUND, f"Method not found: {method}", method)

    @classmethod
    def invalid_params(cls, data: Any | None = None) -> "JSONRPCError":
        """Create invalid params error."""
        return cls(ErrorCode.INVALID_PARAMS, "Invalid params", data)

    @classmethod
    def internal_error(cls, data: Any | None = None) -> "JSONRPCError":
        """Create internal error.

        Leave ``data`` unset on any path reachable by a remote peer: an
        exception's text names psycopg/redis internals and filesystem paths,
        and ``to_dict`` serializes ``data`` verbatim into the wire response.
        Log the exception instead — the HTTP surface makes the same choice in
        ``baselith.core.api.errors.unhandled_exception_handler``.
        """
        return cls(ErrorCode.INTERNAL_ERROR, "Internal error", data)

    @classmethod
    def task_not_found(cls, task_id: str) -> "JSONRPCError":
        """Create task not found error."""
        return cls(ErrorCode.TASK_NOT_FOUND, f"Task not found: {task_id}", task_id)

    @classmethod
    def push_notification_not_supported(cls) -> "JSONRPCError":
        """Create push-notification-not-supported error (A2A -32003)."""
        return cls(
            ErrorCode.PUSH_NOTIFICATION_NOT_SUPPORTED,
            "Push notifications are not supported by this agent",
        )


@dataclass
class JSONRPCRequest:
    """
    JSON-RPC 2.0 Request object.

    Per spec: https://www.jsonrpc.org/specification#request_object
    """

    method: str
    id: str | int = field(default_factory=lambda: str(uuid.uuid4()))
    params: dict[str, Any] | None = None
    jsonrpc: str = field(default="2.0", init=False)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        result: dict[str, Any] = {
            "jsonrpc": self.jsonrpc,
            "method": self.method,
            "id": self.id,
        }
        if self.params is not None:
            result["params"] = self.params
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "JSONRPCRequest":
        """Deserialize from dictionary."""
        return cls(
            method=data["method"],
            id=data.get("id", str(uuid.uuid4())),
            params=data.get("params"),
        )

    @classmethod
    def message_send(
        cls,
        message: dict[str, Any],
        context_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> "JSONRPCRequest":
        """Create a message/send request.

        ``context_id`` goes on the message, where the specification puts it
        (``MessageSendParams`` has no ``contextId``); a context the message
        already carries is kept. The caller's dict is not modified.
        """
        if context_id and not message.get("contextId"):
            message = {**message, "contextId": context_id}
        params: dict[str, Any] = {"message": message}
        if metadata:
            params["metadata"] = metadata
        return cls(method=A2AMethod.MESSAGE_SEND.value, params=params)

    @classmethod
    def tasks_get(
        cls,
        task_id: str,
        history_length: int | None = None,
    ) -> "JSONRPCRequest":
        """Create a tasks/get request."""
        params: dict[str, Any] = {"id": task_id}
        if history_length is not None:
            params["historyLength"] = history_length
        return cls(method=A2AMethod.TASKS_GET.value, params=params)

    @classmethod
    def tasks_cancel(cls, task_id: str) -> "JSONRPCRequest":
        """Create a tasks/cancel request."""
        return cls(method=A2AMethod.TASKS_CANCEL.value, params={"id": task_id})


@dataclass
class JSONRPCResponse:
    """
    JSON-RPC 2.0 Response object.

    Per spec: https://www.jsonrpc.org/specification#response_object
    Either result or error must be present, but not both.
    """

    id: str | int | None
    result: Any | None = None
    error: JSONRPCError | None = None
    jsonrpc: str = field(default="2.0", init=False)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        data: dict[str, Any] = {
            "jsonrpc": self.jsonrpc,
            "id": self.id,
        }
        if self.error is not None:
            data["error"] = self.error.to_dict()
        else:
            data["result"] = self.result
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "JSONRPCResponse":
        """Deserialize from dictionary."""
        error = None
        if "error" in data:
            error = JSONRPCError.from_dict(data["error"])
        return cls(
            id=data.get("id"),
            result=data.get("result"),
            error=error,
        )

    @classmethod
    def success(cls, request_id: str | int, result: Any) -> "JSONRPCResponse":
        """Create a success response."""
        return cls(id=request_id, result=result)

    @classmethod
    def failure(
        cls,
        request_id: str | int | None,
        error: JSONRPCError,
    ) -> "JSONRPCResponse":
        """Create an error response."""
        return cls(id=request_id, error=error)

    @property
    def is_success(self) -> bool:
        """Check if response is successful."""
        return self.error is None


# ---------------------------------------------------------------------------
# Legacy (pre-JSON-RPC) wrappers
# ---------------------------------------------------------------------------
# Re-exported at their original import path; the definitions moved to
# baselith.core.a2a.protocol_legacy to keep this module under the 500-line cap. The
# import is at the bottom because that module imports MessageType from here.
from baselith.core.a2a.protocol_legacy import (  # noqa: E402
    A2AMessage,
    A2ARequest,
    A2AResponse,
)

__all__ = [
    "DEPRECATED_PUSH_NOTIFICATION_METHODS",
    "PUSH_NOTIFICATION_METHODS",
    "A2AMessage",
    "A2AMethod",
    "A2ARequest",
    "A2AResponse",
    "ErrorCode",
    "JSONRPCError",
    "JSONRPCRequest",
    "JSONRPCResponse",
    "MessageType",
    "canonical_error_code",
]
