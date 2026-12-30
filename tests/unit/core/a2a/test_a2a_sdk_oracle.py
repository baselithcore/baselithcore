"""Cross-check the A2A wire against the official 0.3.x pydantic types.

Skipped unless the ``a2a-sdk`` 0.3.x package is importable (it is not a test
dependency; a scheduled job that installs it runs this module). When it is, a
Task, a Message and the error table that BaselithCore emits are validated by the
types a third-party peer would use, so a drift in the wire shows up here rather
than in somebody else's client.
"""

from __future__ import annotations

import pytest

sdk = pytest.importorskip("a2a.types")

from baselith.core.a2a.agent_card import AgentCard  # noqa: E402
from baselith.core.a2a.protocol import ErrorCode  # noqa: E402
from baselith.core.a2a.server import EchoA2AServer  # noqa: E402
from baselith.core.a2a.types import Message  # noqa: E402

_SDK_ERRORS = {
    "TASK_NOT_FOUND": "TaskNotFoundError",
    "TASK_NOT_CANCELABLE": "TaskNotCancelableError",
    "PUSH_NOTIFICATION_NOT_SUPPORTED": "PushNotificationNotSupportedError",
    "UNSUPPORTED_OPERATION": "UnsupportedOperationError",
    "CONTENT_TYPE_NOT_SUPPORTED": "ContentTypeNotSupportedError",
    "INVALID_AGENT_RESPONSE": "InvalidAgentResponseError",
    "AUTHENTICATED_EXTENDED_CARD_NOT_CONFIGURED": (
        "AuthenticatedExtendedCardNotConfiguredError"
    ),
}


@pytest.mark.parametrize(("member", "sdk_name"), sorted(_SDK_ERRORS.items()))
def test_error_codes_match_the_sdk(member: str, sdk_name: str) -> None:
    assert getattr(ErrorCode, member) == getattr(sdk, sdk_name)().code


async def test_a_task_validates_against_the_sdk() -> None:
    server = EchoA2AServer(AgentCard(name="oracle", description="Oracle"))
    message = Message.user_message("hi", contextId="ctx-1").to_dict()

    response = await server.dispatch(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "message/send",
            "params": {"message": message},
        }
    )

    task = sdk.Task.model_validate(response["result"])
    assert task.context_id == "ctx-1"
    assert isinstance(task.status.timestamp, str)
    assert all(m.kind == "message" for m in task.history or [])


def test_a_message_with_ids_validates_against_the_sdk() -> None:
    wire = Message.user_message(
        "hi", taskId="t-1", contextId="c-1", referenceTaskIds=["t-0"]
    ).to_dict()

    parsed = sdk.Message.model_validate(wire)

    assert (parsed.task_id, parsed.context_id) == ("t-1", "c-1")
