"""``mas_llm_errors_total`` counts LLM calls that end in an exception.

It is the numerator of the shipped ``BaselithcoreLlmErrorRatio`` alert, which
could never fire while the counter was registered and incremented nowhere.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from prometheus_client import REGISTRY

from baselith.core.observability._llm_error_metric import (
    is_llm_call,
    record_llm_call_error,
)
from baselith.core.observability.tracing import Tracer

MODEL = "test-llm-error-metric-model"


def _errors(error_type: str, model: str = MODEL) -> float:
    value = REGISTRY.get_sample_value(
        "mas_llm_errors_total", {"model": model, "error_type": error_type}
    )
    return value or 0.0


def _chat(model: str = MODEL, operation: str = "chat") -> dict[str, Any]:
    return {"gen_ai.operation.name": operation, "gen_ai.request.model": model}


class _ProviderDown(Exception):
    pass


def test_a_failed_llm_span_counts_one_error_by_model_and_type() -> None:
    tracer = Tracer("llm-service")
    before = _errors("_ProviderDown")
    with pytest.raises(_ProviderDown):
        with tracer.start_span(f"chat {MODEL}", attributes=_chat()):
            raise _ProviderDown("503")
    assert _errors("_ProviderDown") == before + 1


def test_a_successful_llm_span_counts_nothing() -> None:
    tracer = Tracer("llm-service")
    before = _errors("_ProviderDown")
    with tracer.start_span(f"chat {MODEL}", attributes=_chat()):
        pass
    assert _errors("_ProviderDown") == before


@pytest.mark.parametrize(
    "attributes",
    [
        {},
        {"gen_ai.operation.name": "embeddings", "gen_ai.request.model": MODEL},
        {"gen_ai.operation.name": "execute_tool", "gen_ai.request.model": MODEL},
    ],
)
def test_spans_that_are_not_llm_calls_are_not_counted(
    attributes: dict[str, Any],
) -> None:
    tracer = Tracer("other")
    before = _errors("_ProviderDown")
    with pytest.raises(_ProviderDown):
        with tracer.start_span("work", attributes=attributes):
            raise _ProviderDown("boom")
    assert _errors("_ProviderDown") == before


def test_a_nested_llm_span_is_counted_once() -> None:
    tracer = Tracer("llm-service")
    before = _errors("_ProviderDown")
    with pytest.raises(_ProviderDown):
        with tracer.start_span("outer", attributes=_chat()):
            with tracer.start_span("inner", attributes=_chat()):
                raise _ProviderDown("503")
    assert _errors("_ProviderDown") == before + 1


def test_an_inner_failure_the_outer_call_recovers_from_is_not_an_error() -> None:
    # A fallback stage answering is a success; the fallback counter covers it.
    tracer = Tracer("llm-service")
    before = _errors("_ProviderDown")
    with tracer.start_span("outer", attributes=_chat()):
        try:
            with tracer.start_span("inner", attributes=_chat()):
                raise _ProviderDown("primary down")
        except _ProviderDown:
            pass
    assert _errors("_ProviderDown") == before


def test_a_failed_local_call_has_the_label_of_its_successes() -> None:
    from baselith.core.services.llm._telemetry import record_genai_metrics

    record_genai_metrics("ollama", MODEL, duration_seconds=0.1)
    record_llm_call_error(
        {**_chat(), "gen_ai.provider.name": "ollama"}, None, _ProviderDown()
    )

    label = f"ollama/{MODEL}"
    assert _errors("_ProviderDown", model=label) == 1
    answered = REGISTRY.get_sample_value(
        "gen_ai_client_operation_duration_seconds_count",
        {
            "gen_ai_provider_name": "ollama",
            "gen_ai_request_model": label,
            "gen_ai_operation_name": "chat",
        },
    )
    assert answered == 1


def test_a_missing_model_is_labelled_unknown() -> None:
    before = _errors("_ProviderDown", model="unknown")
    record_llm_call_error({"gen_ai.operation.name": "chat"}, None, _ProviderDown())
    assert _errors("_ProviderDown", model="unknown") == before + 1


def test_a_broken_registry_never_changes_the_outcome() -> None:
    tracer = Tracer("llm-service")
    with patch(
        "baselith.core.observability.metrics.LLM_ERRORS_TOTAL.labels",
        side_effect=RuntimeError("registry down"),
    ):
        with pytest.raises(_ProviderDown):
            with tracer.start_span(f"chat {MODEL}", attributes=_chat()):
                raise _ProviderDown("503")


def test_is_llm_call() -> None:
    assert is_llm_call(_chat())
    assert is_llm_call(_chat(operation="text_completion"))
    assert not is_llm_call(None)
    assert not is_llm_call({})
    assert not is_llm_call(_chat(operation="embeddings"))
