"""A synchronous callback runs in a thread, and still in the run that called it."""

from __future__ import annotations

from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider

from baselith.core.context import (
    get_current_run_id,
    get_current_tenant_id,
    run_scope,
    set_tenant_context,
)
from baselith.core.events import EventBus
from baselith.core.human.interaction import HumanIntervention

pytestmark = [pytest.mark.unit]


def _where() -> tuple[int, str | None]:
    return trace.get_current_span().get_span_context().trace_id, get_current_run_id()


async def test_event_handlers_run_in_the_trace_of_the_event() -> None:
    seen: dict[str, Any] = {}

    def _sync(data: dict[str, Any]) -> None:
        seen["sync"] = _where()

    async def _async(data: dict[str, Any]) -> None:
        seen["async"] = _where()

    bus = EventBus()
    bus.subscribe("parcel.sent", _sync)
    bus.subscribe("parcel.sent", _async)
    with TracerProvider().get_tracer("t").start_as_current_span("run") as span:
        with run_scope("run-1"):
            await bus.emit("parcel.sent", {})

    here = (span.get_span_context().trace_id, "run-1")
    assert seen == {"sync": here, "async": here}


async def test_a_handler_cannot_change_the_context_of_the_caller() -> None:
    def _rebinds(data: dict[str, Any]) -> None:
        set_tenant_context("other")

    bus = EventBus()
    bus.subscribe("parcel.sent", _rebinds)
    before = get_current_tenant_id()
    await bus.emit("parcel.sent", {})
    assert get_current_tenant_id() == before


async def test_a_human_callback_runs_in_the_trace_that_asked() -> None:
    seen: list[Any] = []

    def _answer(request: Any) -> str:
        seen.append(_where())
        return "yes"

    with TracerProvider().get_tracer("t").start_as_current_span("run") as span:
        with run_scope("run-1"):
            await HumanIntervention(callback=_answer).ask_input("go on?")

    assert seen == [(span.get_span_context().trace_id, "run-1")]
