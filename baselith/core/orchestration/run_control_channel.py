"""What one process asks of another about the runs it executes.

The Redis connection of :mod:`baselith.core.orchestration.run_events_bridge`
carries the requests. ``control:run:<run_id>`` with
``{"op": "cancel", "reason": ...}`` asks whichever replica executes the run to
cancel it (see :mod:`baselith.core.orchestration.run_control`). Every replica
hears it; only the one that has the run registered acts, and it acts on no
other run. ``{"op": "message", "id": ..., "text": ...}`` hands that replica a
message from the run's user (:mod:`baselith.core.orchestration.run_messages`).
A third message, on ``control:stops``, says that the stops in force changed
(:mod:`baselith.core.orchestration.run_stops`): every process reads them again and
cancels the runs they cover.

**Answers.** ``PUBLISH`` counts who listens, and the sender listens too, so its
count says nothing about the process that executes the run. A cancel and a stop
therefore carry an ``ack`` id, and whoever obeyed answers on
``control:ack:<id>``. No answer within :data:`ACK_TIMEOUT_SECONDS` means the
request is not confirmed.

The control channel trusts Redis exactly as the event channel does: anything that
can publish to this Redis can cancel a run or speak to it as its user.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.orchestration.run_stops import StopFlags

logger = get_logger(__name__)

#: Channel prefix of the cross-replica run-control messages.
RUN_CONTROL_CHANNEL_PREFIX = "control:run:"

#: Channel announcing that the stops in force changed.
RUN_STOPS_CHANNEL = "control:stops"

#: Channel prefix of the answers to a cancel or a stop.
RUN_ACK_CHANNEL_PREFIX = "control:ack:"

#: What a process subscribes to in order to be reached.
CONTROL_PATTERNS = (
    f"{RUN_CONTROL_CHANNEL_PREFIX}*",
    RUN_STOPS_CHANNEL,
    f"{RUN_ACK_CHANNEL_PREFIX}*",
)

#: Longest a request waits for the processes that must obey it to say so.
ACK_TIMEOUT_SECONDS = 3.0


class RunControlChannel:
    """Both ends of the control channel; its subclass owns the subscription."""

    def __init__(self, publisher: Any | None) -> None:
        self._publisher = publisher
        self._receiving: set[asyncio.Task[None]] = set()
        #: Where the answers to this process's own requests go, by ``ack`` id.
        self._asked: dict[str, asyncio.Queue[dict[str, Any]]] = {}
        #: This process's copy of the stops in force; ``None`` until started.
        self.stops: StopFlags | None = None

    # -- asking ------------------------------------------------------------

    async def publish_cancel(self, run_id: str, reason: str | None = None) -> bool:
        """Ask the process executing ``run_id`` to cancel it; True if it did.

        False when nobody answered in time (no process with the bridge on
        executes the run, or Redis is down) and when the run had already ended
        where it executed: read its checkpoint to tell the two apart.
        """
        _, answers = await self._ask(
            f"{RUN_CONTROL_CHANNEL_PREFIX}{run_id}",
            {"op": "cancel", "reason": reason},
            only_one=True,
        )
        return any(answer.get("outcome") == "signalled" for answer in answers)

    async def announce_stops(self) -> tuple[int, list[dict[str, Any]]]:
        """Tell every process that the stops changed.

        Returns:
            How many processes were told, and the answers of those that hold the
            current stops (``{"process": "<host>:<pid>"}``).
        """
        revision = self.stops.revision if self.stops is not None else 0
        return await self._ask(RUN_STOPS_CHANNEL, {"op": "stops", "revision": revision})

    async def _ask(
        self, channel: str, message: dict[str, Any], *, only_one: bool = False
    ) -> tuple[int, list[dict[str, Any]]]:
        """Publish ``message`` and collect the answers; ``(told, answers)``."""
        ack = uuid.uuid4().hex
        inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._asked[ack] = inbox
        answers: list[dict[str, Any]] = []
        try:
            told = await self._publish(channel, {**message, "ack": ack})
            expected = min(told, 1) if only_one else told
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(ACK_TIMEOUT_SECONDS):
                    while len(answers) < expected:
                        answers.append(await inbox.get())
        finally:
            del self._asked[ack]
        return told, answers

    async def publish_message(self, run_id: str, message_id: str, text: str) -> bool:
        """Hand the replica executing ``run_id`` a message from its user.

        False when it certainly reached nobody. True says that it was published,
        this process's own listener included: the sender finds the message on the
        run's checkpoint once the replica has stored it.
        """
        channel = f"{RUN_CONTROL_CHANNEL_PREFIX}{run_id}"
        message = {"op": "message", "id": message_id, "text": text}
        return await self._publish(channel, message) > 0

    async def _publish(self, channel: str, message: dict[str, Any]) -> int:
        """Publish one control message; how many processes heard it."""
        publisher = self._publisher
        if publisher is None:
            return 0
        try:
            return int(await publisher.publish(channel, json.dumps(message)))
        except Exception as exc:
            logger.warning(
                "run_control_publish_failed",
                extra={"channel": channel, "error": str(exc)},
            )
            return 0

    # -- obeying -----------------------------------------------------------

    def _handle_control(self, channel: str, data: Any) -> None:
        """Apply one control message to this process."""
        try:
            message = json.loads(data)
        except (TypeError, ValueError):
            message = None
        if not isinstance(message, dict):
            logger.warning("run_control_malformed_message", extra={"channel": channel})
        elif channel.startswith(RUN_ACK_CHANNEL_PREFIX):
            inbox = self._asked.get(channel.removeprefix(RUN_ACK_CHANNEL_PREFIX))
            if inbox is not None:
                inbox.put_nowait(message)
        elif channel == RUN_STOPS_CHANNEL:
            self._in_background(self._obey_stops(message), "run-stops-obey")
        else:
            self._handle_run_control(
                channel.removeprefix(RUN_CONTROL_CHANNEL_PREFIX), message
            )

    def _handle_run_control(self, run_id: str, message: dict[str, Any]) -> None:
        """Apply one message to its run, if this process executes it."""
        from baselith.core.orchestration.run_control import get_run_control
        from baselith.core.orchestration.run_messages import receive_message

        control = get_run_control()
        if message.get("op") == "cancel":
            reason = message.get("reason")
            outcome = control.request_cancel(
                run_id, reason if isinstance(reason, str) else None
            )
            # Silence is the answer of a process that does not have the run.
            if outcome != "unknown":
                self._in_background(
                    self._answer(message, {"outcome": outcome}), "run-control-ack"
                )
        elif message.get("op") == "message" and control.is_local(run_id):
            # On its own task: a slow store must not hold the listener up.
            self._in_background(receive_message(run_id, message), "run-message-receive")

    def _in_background(self, work: Coroutine[Any, Any, None], name: str) -> None:
        task = asyncio.get_running_loop().create_task(work, name=name)
        self._receiving.add(task)
        task.add_done_callback(self._receiving.discard)

    async def _answer(self, message: dict[str, Any], answer: dict[str, Any]) -> None:
        """Tell whoever sent ``message`` that it was obeyed."""
        ack = message.get("ack")
        if isinstance(ack, str) and ack:
            await self._publish(f"{RUN_ACK_CHANNEL_PREFIX}{ack}", answer)

    async def _obey_stops(self, message: dict[str, Any]) -> None:
        """Read the stops again, cancel what they cover, then answer."""
        from baselith.core.orchestration.checkpoint_lease import process_id

        if self.stops is None or not await self._sync_stops():
            return
        revision = message.get("revision")
        if isinstance(revision, int) and self.stops.revision >= revision:
            await self._answer(message, {"process": process_id()})

    async def _sync_stops(self) -> bool:
        """Read the stops and cancel the runs they cover; False when unreadable."""
        from baselith.core.orchestration.run_control import get_run_control

        read = self.stops is not None and await self.stops.refresh()
        get_run_control().apply_stops()
        return read


__all__ = [
    "ACK_TIMEOUT_SECONDS",
    "CONTROL_PATTERNS",
    "RUN_ACK_CHANNEL_PREFIX",
    "RUN_CONTROL_CHANNEL_PREFIX",
    "RUN_STOPS_CHANNEL",
    "RunControlChannel",
]
