"""A2A 0.3.0 wire shape: ``Message`` ids and ``kind``, ISO-8601 status timestamps.

Three things a conformant peer reads off every response, each of which used to
be wrong:

* ``Message`` carried no ``kind`` and dropped ``taskId`` / ``contextId`` on the
  way in, so a peer could never continue a conversation (an ``input-required``
  reply started a brand-new context).
* ``TaskStatus.timestamp`` went out as a float where the spec has an ISO-8601
  string, so a validating peer rejected every task it was handed.

The reading side stays tolerant: rows persisted before the change and peers on
the older wire carry float timestamps and message-less ids, and both still load.
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from baselith.core.a2a.agent_card import AgentCard
from baselith.core.a2a.protocol import ErrorCode, JSONRPCRequest
from baselith.core.a2a.server import A2AServer, EchoA2AServer
from baselith.core.a2a.task_orphans import is_orphaned
from baselith.core.a2a.task_store_postgres import PostgresTaskStore
from baselith.core.a2a.types import (
    Message,
    Task,
    TaskState,
    TaskStatus,
    format_status_timestamp,
)

_ISO_MS_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
_EPOCH = 1_767_225_600.0  # 2026-01-01T00:00:00Z


def _card() -> AgentCard:
    return AgentCard(name="wire-ids", description="Wire id tests")


class _Recorder(EchoA2AServer):
    """Echo server that remembers what ``handle_message`` was given."""

    def __init__(self) -> None:
        super().__init__(_card())
        self.seen: list[tuple[Message, str]] = []

    async def handle_message(  # type: ignore[override]
        self,
        message: Message,
        context_id: str,
        metadata: dict[str, Any] | None = None,
    ) -> Task:
        self.seen.append((message, context_id))
        return await super().handle_message(message, context_id, metadata)


def _send(message: dict[str, Any], **params: Any) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/send",
        "params": {"message": message, **params},
    }


def _message(**extra: Any) -> dict[str, Any]:
    return {
        "role": "user",
        "parts": [{"kind": "text", "text": "hello"}],
        "messageId": "m-1",
        **extra,
    }


# ---------------------------------------------------------------------------
# Message: kind and ids
# ---------------------------------------------------------------------------


class TestMessageWireShape:
    def test_every_message_carries_kind(self) -> None:
        data = Message.user_message("hi").to_dict()

        assert data["kind"] == "message"

    def test_ids_are_emitted_only_when_set(self) -> None:
        bare = Message.user_message("hi").to_dict()
        assert not {"taskId", "contextId", "referenceTaskIds", "extensions"} & set(bare)

        full = Message.user_message(
            "hi",
            taskId="t-1",
            contextId="c-1",
            referenceTaskIds=["t-0"],
            extensions=["https://example.test/ext/v1"],
        ).to_dict()
        assert full["taskId"] == "t-1"
        assert full["contextId"] == "c-1"
        assert full["referenceTaskIds"] == ["t-0"]
        assert full["extensions"] == ["https://example.test/ext/v1"]

    def test_ids_survive_a_round_trip(self) -> None:
        original = Message.agent_message("ok", taskId="t-1", contextId="c-1")

        restored = Message.from_dict(original.to_dict())

        assert (restored.taskId, restored.contextId) == ("t-1", "c-1")
        assert restored.messageId == original.messageId

    def test_a_pre_change_message_without_kind_or_ids_still_loads(self) -> None:
        legacy = {"role": "user", "parts": [{"kind": "text", "text": "x"}]}

        message = Message.from_dict(legacy)

        assert message.taskId is None
        assert message.contextId is None
        assert message.referenceTaskIds is None

    def test_messages_nested_in_a_task_carry_kind_too(self) -> None:
        task = Task.create(TaskState.COMPLETED, "c-1")
        reply = Message.agent_message("done")
        task.add_message(reply)
        task.update_state(TaskState.COMPLETED, reply)

        data = task.to_dict()

        assert data["history"][0]["kind"] == "message"
        assert data["status"]["message"]["kind"] == "message"

    def test_message_send_builder_puts_the_context_on_the_message(self) -> None:
        request = JSONRPCRequest.message_send(
            Message.user_message("hi").to_dict(), context_id="c-1"
        )

        assert request.params is not None
        assert request.params["message"]["contextId"] == "c-1"
        assert "contextId" not in request.params

    def test_builder_does_not_overwrite_a_context_the_message_carries(self) -> None:
        own = Message.user_message("hi", contextId="own").to_dict()

        request = JSONRPCRequest.message_send(own, context_id="other")

        assert request.params is not None
        assert request.params["message"]["contextId"] == "own"

    def test_builder_leaves_the_callers_dict_alone(self) -> None:
        mine = Message.user_message("hi").to_dict()

        JSONRPCRequest.message_send(mine, context_id="c-1")

        assert "contextId" not in mine


# ---------------------------------------------------------------------------
# Timestamps
# ---------------------------------------------------------------------------


class TestStatusTimestamp:
    def test_emitted_as_iso_8601_utc_with_milliseconds(self) -> None:
        status = TaskStatus(state=TaskState.WORKING, timestamp=_EPOCH + 0.1234)

        assert status.to_dict()["timestamp"] == "2026-01-01T00:00:00.123Z"

    def test_a_default_status_serialises_to_a_string(self) -> None:
        stamp = Task.create().to_dict()["status"]["timestamp"]

        assert isinstance(stamp, str)
        assert _ISO_MS_UTC.match(stamp)

    def test_the_dataclass_field_stays_epoch_seconds(self) -> None:
        restored = TaskStatus.from_dict(
            TaskStatus(state=TaskState.WORKING, timestamp=_EPOCH).to_dict()
        )

        assert isinstance(restored.timestamp, float)
        assert restored.timestamp == pytest.approx(_EPOCH, abs=0.001)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            pytest.param(_EPOCH, _EPOCH, id="float-from-a-stored-row"),
            pytest.param(int(_EPOCH), _EPOCH, id="integer"),
            pytest.param("2026-01-01T00:00:00Z", _EPOCH, id="iso-zulu"),
            pytest.param("2026-01-01T00:00:00.500Z", _EPOCH + 0.5, id="iso-millis"),
            pytest.param("2026-01-01T02:00:00+02:00", _EPOCH, id="iso-offset"),
            pytest.param("2026-01-01T00:00:00", _EPOCH, id="naive-is-utc"),
            pytest.param(str(_EPOCH), _EPOCH, id="numeric-string"),
        ],
    )
    def test_reads_float_and_iso_timestamps(self, raw: Any, expected: float) -> None:
        status = TaskStatus.from_dict({"state": "working", "timestamp": raw})

        assert status.timestamp == pytest.approx(expected, abs=0.001)

    def test_a_missing_timestamp_defaults_to_now(self) -> None:
        before = datetime.now(UTC).timestamp()

        status = TaskStatus.from_dict({"state": "working"})

        assert status.timestamp >= before

    @pytest.mark.parametrize("raw", ["yesterday", "", True, [], {}])
    def test_an_unreadable_timestamp_is_a_value_error(self, raw: Any) -> None:
        with pytest.raises(ValueError, match="timestamp"):
            TaskStatus.from_dict({"state": "working", "timestamp": raw})

    def test_a_legacy_row_still_drives_orphan_detection(self) -> None:
        row = {
            "id": "t-1",
            "kind": "task",
            "status": {"state": "working", "timestamp": _EPOCH},
        }

        assert is_orphaned(Task.from_dict(row), 60.0, now=_EPOCH + 120)
        assert not is_orphaned(Task.from_dict(row), 60.0, now=_EPOCH + 10)

    def test_an_iso_row_drives_orphan_detection_too(self) -> None:
        task = Task.create(TaskState.WORKING)
        task.status = TaskStatus(state=TaskState.WORKING, timestamp=_EPOCH)

        restored = Task.from_dict(task.to_dict())

        assert is_orphaned(restored, 60.0, now=_EPOCH + 120)

    async def test_a_postgres_row_written_before_the_change_still_loads(self) -> None:
        row = {
            "id": "t-old",
            "kind": "task",
            "status": {"state": "working", "timestamp": _EPOCH},
        }
        cursor = MagicMock()
        cursor.execute = AsyncMock()
        cursor.fetchone = AsyncMock(return_value={"data": row})

        @asynccontextmanager
        async def cursor_ctx(*args: Any, **kwargs: Any) -> Any:
            yield cursor

        with patch(
            "baselith.core.a2a.task_store_postgres.get_async_cursor", cursor_ctx
        ):
            task = await PostgresTaskStore().get("t-old")

        assert task is not None
        assert task.status.timestamp == _EPOCH
        # Written back, it takes the specification's form.
        assert task.to_dict()["status"]["timestamp"] == "2026-01-01T00:00:00.000Z"

    def test_format_helper_is_the_single_serialiser(self) -> None:
        assert format_status_timestamp(_EPOCH) == "2026-01-01T00:00:00.000Z"


# ---------------------------------------------------------------------------
# Server: continuing a conversation
# ---------------------------------------------------------------------------


class TestConversationContinuity:
    async def test_message_context_id_is_honoured(self) -> None:
        server = _Recorder()

        response = await server.dispatch(_send(_message(contextId="c-wire")))

        assert server.seen[0][1] == "c-wire"
        assert response["result"]["contextId"] == "c-wire"

    async def test_message_context_wins_over_the_legacy_params_member(self) -> None:
        server = _Recorder()

        await server.dispatch(_send(_message(contextId="from-message"), contextId="p"))

        assert server.seen[0][1] == "from-message"

    async def test_legacy_params_context_still_works(self) -> None:
        server = _Recorder()

        await server.dispatch(_send(_message(), contextId="from-params"))

        assert server.seen[0][1] == "from-params"

    async def test_no_context_anywhere_mints_a_fresh_one(self) -> None:
        server = _Recorder()

        await server.dispatch(_send(_message()))
        await server.dispatch(_send(_message()))

        assert server.seen[0][1] != server.seen[1][1]

    async def test_handler_receives_the_task_id_of_a_follow_up(self) -> None:
        server = _Recorder()
        first = await server.dispatch(_send(_message()))
        task_id = first["result"]["id"]

        await server.dispatch(_send(_message(taskId=task_id)))

        assert server.seen[1][0].taskId == task_id

    async def test_follow_up_with_only_a_task_id_stays_in_that_tasks_context(
        self,
    ) -> None:
        server = _Recorder()
        first = await server.dispatch(_send(_message(contextId="c-conv")))

        await server.dispatch(_send(_message(taskId=first["result"]["id"])))

        assert server.seen[1][1] == "c-conv"

    async def test_unknown_task_id_is_task_not_found(self) -> None:
        server = _Recorder()

        response = await server.dispatch(_send(_message(taskId="no-such-task")))

        assert response["error"]["code"] == ErrorCode.TASK_NOT_FOUND == -32001
        assert server.seen == []

    async def test_unknown_task_id_is_task_not_found_on_the_stream_too(self) -> None:
        server = _Recorder()
        request = _send(_message(taskId="no-such-task"))
        request["method"] = "message/stream"

        events = [event async for event in server.dispatch_stream(request)]

        assert len(events) == 1
        assert events[0]["error"]["code"] == ErrorCode.TASK_NOT_FOUND
        assert server.seen == []

    async def test_stream_honours_the_message_context(self) -> None:
        server = _Recorder()
        request = _send(_message(contextId="c-stream"))
        request["method"] = "message/stream"

        events = [event async for event in server.dispatch_stream(request)]

        assert server.seen[0][1] == "c-stream"
        assert events[0]["result"]["contextId"] == "c-stream"
        assert events[-1]["result"]["final"] is True

    @pytest.mark.parametrize(
        "extra",
        [{"taskId": 7}, {"contextId": ["c"]}, {"referenceTaskIds": "t-0"}],
        ids=["task-id", "context-id", "references"],
    )
    async def test_a_malformed_id_member_is_invalid_params(
        self, extra: dict[str, Any]
    ) -> None:
        server = _Recorder()

        response = await server.dispatch(_send(_message(**extra)))

        assert response["error"]["code"] == ErrorCode.INVALID_PARAMS
        assert server.seen == []

    async def test_a_store_failure_while_resolving_is_an_internal_error(self) -> None:
        server = _Recorder()

        async def boom(task_id: str) -> Task | None:
            raise RuntimeError("store down with secret detail")

        server.task_store.get = boom  # type: ignore[method-assign]

        response = await server.dispatch(_send(_message(taskId="t-1")))

        assert response["error"]["code"] == ErrorCode.INTERNAL_ERROR
        assert "secret detail" not in str(response)


def test_the_base_class_is_still_abstract() -> None:
    with pytest.raises(TypeError):
        A2AServer(_card())  # type: ignore[abstract]
