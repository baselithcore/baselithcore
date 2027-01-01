"""Why a run failed, as one code every layer reads the same way.

A handler can fail by raising or by returning ``{"error": True}``. Either way
the run's outcome is decided once, in the orchestrator, and carries an
``error_code`` that the checkpoint, the chat response, the queued job and the
HTTP status are derived from:

* ``budget_exceeded``: a cap of the request, the deployment or the tenant
  stopped it. Several layers own such a cap and each raises a class of its own.
* ``provider_unavailable``: the model, or another service the answer needed,
  was unreachable, overloaded or too slow. Worth retrying later.
* ``input_blocked``: a guardrail refused the request before it ran.
* ``invalid_request``: the handler cannot serve what was asked (no image to
  analyze, an unknown strategy). Sending it again changes nothing.
* ``run_failed``: anything else.

:func:`steers_run` names the exceptions a handler must let through: they pause
or end the run, and only the orchestrator knows how.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from baselith.core.orchestration.autonomy import ApprovalPendingError
from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.core.orchestration.limits import BudgetExceededError

__all__ = [
    "BUDGET_EXCEEDED",
    "ERROR_CODE_KEY",
    "INPUT_BLOCKED",
    "INVALID_REQUEST",
    "PROVIDER_UNAVAILABLE",
    "RUN_ERROR_CODE_KEY",
    "REQUEST_REFUSALS",
    "RUN_FAILED",
    "failure_code",
    "failure_reason",
    "is_budget_error",
    "result_error_code",
    "steers_run",
]

BUDGET_EXCEEDED = "budget_exceeded"
PROVIDER_UNAVAILABLE = "provider_unavailable"
INPUT_BLOCKED = "input_blocked"
INVALID_REQUEST = "invalid_request"
RUN_FAILED = "run_failed"

#: The codes that say something about the request, not about the service.
REQUEST_REFUSALS = frozenset({INPUT_BLOCKED, INVALID_REQUEST})

#: Result key naming the code of a failed run.
ERROR_CODE_KEY = "error_code"
#: Context key a *stream* that failed or was refused leaves its code under: its
#: chunks are text, so nothing else tells the failure line from an answer.
RUN_ERROR_CODE_KEY = "run_error_code"

#: Longest failure text copied onto a checkpoint.
_MAX_REASON_CHARS = 500
#: Longest ``raise ... from ...`` chain followed.
_MAX_CHAIN = 8


def _chain(exc: BaseException) -> Iterator[BaseException]:
    """``exc`` and what caused it, outermost first."""
    current: BaseException | None = exc
    for _ in range(_MAX_CHAIN):
        if current is None:
            return
        yield current
        current = current.__cause__ or current.__context__


def _budget_errors() -> tuple[type[BaseException], ...]:
    """Every class that means "a cap was hit"; imported when something failed."""
    from baselith.core.middleware import cost_control
    from baselith.core.quotas.cost_budgets import CostBudgetExceededError
    from baselith.core.services.llm import exceptions as llm_errors

    return (
        BudgetExceededError,
        cost_control.BudgetExceededError,
        llm_errors.BudgetExceededError,
        CostBudgetExceededError,
    )


def is_budget_error(exc: BaseException) -> bool:
    """Whether ``exc`` is, or was caused by, a cap being hit."""
    budget_errors = _budget_errors()
    return any(isinstance(link, budget_errors) for link in _chain(exc))


def _is_unavailable(exc: BaseException) -> bool:
    from baselith.core.models.fallback import AllProvidersFailedError
    from baselith.core.resilience.circuit_breaker import CircuitBreakerError
    from baselith.core.resilience.retry import TimeoutError as RetryTimeoutError
    from baselith.core.services.llm.errors import LLMClientError, LLMRefusalError
    from baselith.core.services.llm.exceptions import LLMProviderError
    from baselith.core.services.vectorstore.exceptions import VectorStoreError

    if isinstance(exc, LLMClientError | LLMRefusalError):
        return False  # the provider answered: retrying sends the same request
    return isinstance(
        exc,
        (
            LLMProviderError,
            VectorStoreError,
            AllProvidersFailedError,
            CircuitBreakerError,
            RetryTimeoutError,
            TimeoutError,
            ConnectionError,
        ),
    )


def failure_code(exc: BaseException) -> str:
    """The code of a run that ``exc`` ended."""
    if is_budget_error(exc):
        return BUDGET_EXCEEDED
    if any(_is_unavailable(link) for link in _chain(exc)):
        return PROVIDER_UNAVAILABLE
    return RUN_FAILED


def steers_run(exc: BaseException) -> bool:
    """Whether a handler must re-raise ``exc`` instead of reporting a failure.

    An approval pause, a lost lease and an exhausted budget are decisions about
    the run, not about the handler's work.
    """
    return isinstance(
        exc, ApprovalPendingError | CheckpointConflictError
    ) or is_budget_error(exc)


def result_error_code(result: dict[str, Any]) -> str | None:
    """The code of a handler result, ``None`` when it is not an error."""
    if not result.get("error"):
        return None
    code = result.get(ERROR_CODE_KEY)
    if isinstance(code, str) and code:
        return code
    return BUDGET_EXCEEDED if result.get("budget_exceeded") else RUN_FAILED


def failure_reason(result: dict[str, Any]) -> str:
    """What to record on the checkpoint of a run that returned an error.

    The handler's technical detail when it gave one, else what it told the
    caller, bounded and led by the code.
    """
    code = result_error_code(result) or RUN_FAILED
    metadata = result.get("metadata")
    detail = metadata.get("error") if isinstance(metadata, dict) else None
    text = str(detail or result.get("response") or "")[:_MAX_REASON_CHARS].strip()
    return f"{code}: {text}" if text else code
