"""Prometheus metrics for chat operations (split from the chat service)."""

from __future__ import annotations

from typing import Any

__all__ = ["failure_label", "record_chat_metric"]


def failure_label(failure: BaseException | dict[str, Any] | str | None) -> str:
    """The ``reason`` of a failed chat, one of a fixed set.

    A chat that failed answers HTTP 200, so this counter is what an alert on the
    service reads. It has to tell a model that is down from a request that was
    refused: counted together, a client sending blocked prompts would page.

    Args:
        failure: What ended the chat: an exception, an orchestrator result or an
            error code (see :mod:`baselith.core.orchestration.run_failure`).

    Returns:
        ``provider_unavailable``, ``run_failed``, ``budget_exceeded``,
        ``input_blocked``, ``invalid_request``, or ``conflict`` for a run that is
        still going elsewhere. A handler's own code counts as ``run_failed``, so
        that the label keeps a fixed number of values.
    """
    from baselith.core.orchestration import run_failure
    from baselith.core.orchestration.checkpoint_errors import CheckpointLeaseHeldError
    from baselith.core.services.chat.exceptions import InputBlockedError
    from baselith.core.services.chat.utils.collection import CollectionNotExposedError

    if isinstance(failure, CheckpointLeaseHeldError):
        return "conflict"
    if isinstance(failure, InputBlockedError):
        return run_failure.INPUT_BLOCKED
    if isinstance(failure, CollectionNotExposedError):
        return run_failure.INVALID_REQUEST
    if isinstance(failure, BaseException):
        return run_failure.failure_code(failure)
    code = (
        run_failure.result_error_code(failure) if isinstance(failure, dict) else failure
    )
    known = run_failure.REQUEST_REFUSALS | {
        run_failure.BUDGET_EXCEEDED,
        run_failure.PROVIDER_UNAVAILABLE,
    }
    return code if code in known and code is not None else run_failure.RUN_FAILED


def record_chat_metric(
    name: str,
    route: str = "",
    value: float | None = None,
    failure: BaseException | dict[str, Any] | str | None = None,
) -> None:
    """Update one chat metric.

    Args:
        name: Metric identifier (e.g., ``chat_requests_total``).
        route: Call context (``sync``, ``async``, ``stream``).
        value: Optional numeric value (e.g., latency duration).
        failure: What ended a failed chat (see :func:`failure_label`).
    """
    try:
        from baselith.core.observability.metrics import (
            CHAT_REQUEST_ERRORS_TOTAL,
            CHAT_REQUEST_LATENCY_SECONDS,
            CHAT_REQUESTS_TOTAL,
        )

        if name == "chat_requests_total":
            CHAT_REQUESTS_TOTAL.labels(route=route).inc()
        elif name == "chat_request_errors_total":
            CHAT_REQUEST_ERRORS_TOTAL.labels(
                route=route, reason=failure_label(failure)
            ).inc()
        elif name == "chat_request_latency" and value is not None:
            CHAT_REQUEST_LATENCY_SECONDS.labels(route=route).observe(value)
    except ImportError:
        pass  # Fallback: ignore metrics if the module is unavailable or disabled.
