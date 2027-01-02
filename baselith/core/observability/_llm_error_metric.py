"""Count LLM calls that end in an exception: ``mas_llm_errors_total``.

The LLM service records the semconv duration histogram
(``gen_ai_client_operation_duration_seconds``) only for a call that returned,
so on its own a deployment could see how many calls succeeded but not how
many failed, and the shipped ``BaselithcoreLlmErrorRatio`` alert had nothing
to divide. Every LLM call path (text, streaming, structured, message API)
runs inside a ``chat <model>`` span opened by
:class:`~baselith.core.observability.tracing.Tracer`, carrying
``gen_ai.operation.name`` and ``gen_ai.request.model``; the tracer calls
:func:`record_llm_call_error` when an exception leaves such a span. Counting
there needs no change to the call paths and sees every failure, sampled
trace or not.

What counts:

* a span whose ``gen_ai.operation.name`` is an LLM operation (``chat``,
  ``text_completion``, ``generate_content``). Embedding and tool spans carry
  the same attribute with another value and are not LLM calls here;
* an exception that leaves the span — after the fallback chain has run, so a
  primary failure a fallback stage answered is a success (that case is
  ``mas_llm_fallback_served_total``);
* once per call: an LLM span nested in another one leaves the count to the
  outer span, which sees the same exception if it propagates.

``model`` is named by
:func:`~baselith.core.observability.genai_semconv.metric_model_label`, like on the
``gen_ai_client_*`` metrics, so the two join. ``error_type`` is the exception's class name. Policy refusals
(``CostBudgetExceededError``, ``BudgetExceededError``,
``QuotaExceededError``) are counted too, under their own names, so a
dashboard can tell a budget hit from a provider outage; the Helm alert
excludes them.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from baselith.core.observability.genai_semconv import (
    GEN_AI_OPERATION_NAME,
    GEN_AI_PROVIDER_NAME,
    GEN_AI_REQUEST_MODEL,
    metric_model_label,
)
from baselith.core.observability.logging import get_logger

__all__ = ["LLM_OPERATIONS", "is_llm_call", "record_llm_call_error"]

logger = get_logger(__name__)

#: ``gen_ai.operation.name`` values that are an LLM call (OTel Gen AI semconv).
LLM_OPERATIONS: frozenset[str] = frozenset(
    {"chat", "text_completion", "generate_content"}
)


def is_llm_call(attributes: Mapping[str, Any] | None) -> bool:
    """Whether span attributes describe an LLM call.

    Args:
        attributes: The span's attributes, or ``None`` for no span.

    Returns:
        ``True`` when ``gen_ai.operation.name`` is one of :data:`LLM_OPERATIONS`.
    """
    if not attributes:
        return False
    return attributes.get(GEN_AI_OPERATION_NAME) in LLM_OPERATIONS


def record_llm_call_error(
    attributes: Mapping[str, Any],
    parent_attributes: Mapping[str, Any] | None,
    exc: BaseException,
) -> None:
    """Count one failed LLM call, when the ending span is one. Never raises.

    Args:
        attributes: Attributes of the span the exception is leaving.
        parent_attributes: Attributes of its parent span, if any.
        exc: The exception leaving the span.
    """
    if not is_llm_call(attributes) or is_llm_call(parent_attributes):
        return
    try:
        from baselith.core.observability.metrics import LLM_ERRORS_TOTAL

        model = metric_model_label(
            attributes.get(GEN_AI_PROVIDER_NAME), attributes.get(GEN_AI_REQUEST_MODEL)
        )
        LLM_ERRORS_TOTAL.labels(model, type(exc).__name__).inc()
    except Exception:  # metrics must never change the outcome of the call
        logger.debug("llm_error_metric_failed", exc_info=True)
