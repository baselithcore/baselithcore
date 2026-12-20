"""A streamed run that pauses for a human decision stays paused.

The stream path caught the pause with its generic failure branch and marked
the checkpoint ``failed``, which discarded the pending decision: the reviewer
could no longer resume the run it was asked about.
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.orchestration.autonomy import ApprovalPendingError
from baselith.core.orchestration.checkpoint import STATUS_AWAITING_APPROVAL
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.orchestration.orchestrator import Orchestrator

pytestmark = pytest.mark.unit


class _PausingStream:
    """Streams a little text, then hits a gated tool with no decision yet."""

    async def handle(self, query: str, context: dict[str, Any]) -> Any:
        checkpoint = context["checkpoint"]
        yield "Looking that up. "
        await checkpoint.await_approval("send_email", "external_comms")
        raise ApprovalPendingError("send_email", "external_comms", checkpoint.run_id)


async def test_a_paused_stream_keeps_its_checkpoint_awaiting_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryCheckpointStore()
    orch = Orchestrator(checkpoint_store=store)
    orch._stream_handlers["s"] = _PausingStream()

    async def classify(query: str) -> str:
        return "s"

    monkeypatch.setattr(orch, "classify_intent_async", classify)
    context: dict[str, Any] = {}

    chunks = [c async for c in orch.process_stream("mail bob", context, run_id="p-1")]

    stored = await store.load("p-1")
    assert stored is not None
    assert stored.status == STATUS_AWAITING_APPROVAL
    assert stored.lease_expires_at is None  # released: the resume may claim it
    # The client is told the run is paused and under which id.
    assert "p-1" in chunks[-1]
    assert context["awaiting_approval"] is True
    assert context["run_id"] == "p-1"
