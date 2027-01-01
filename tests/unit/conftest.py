from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.plugin_host import plugin_host  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def mock_llm_service():
    """
    Mock LLMService for all unit tests to prevent real API calls and configuration errors.
    This fixture automatically patches `baselith.core.services.llm.get_llm_service`.
    """
    with patch("baselith.core.services.llm.get_llm_service") as mock_get:
        mock_service = MagicMock()
        # generate_response is async on the real LLMService — mock it as such
        # so callers that `await` it get a value, not an un-awaitable Mock.
        mock_service.generate_response = AsyncMock(return_value="Mocked LLM Response")
        # Mock streaming response
        mock_service.generate_response_stream.return_value = iter(
            ["Mock", "ed", " stream"]
        )

        mock_get.return_value = mock_service
        yield mock_get


@pytest.fixture(autouse=True)
def reset_circuit_breakers():
    """
    Reset all global circuit breakers before each test to prevent state
    persistence (e.g., trips from previous 'raises_on_error' tests).
    """
    from baselith.core.resilience.circuit_breaker import (
        CircuitState,
        CircuitStats,
        _circuit_breakers,
    )

    for cb in _circuit_breakers.values():
        cb._state = CircuitState.CLOSED
        cb._stats = CircuitStats()
        cb._half_open_attempts = 0


@pytest.fixture(autouse=True)
def reset_cost_context_between_tests():
    """Clear the per-request cost counters around every test.

    ``cost_controller`` counts tokens in a ContextVar that a test initializes
    with ``cost_controller.initialize()`` and nothing restores. In a single
    process (no ``-n``) every later test that reports tokens adds to it until
    the 10 000-token agent cap trips in an unrelated test. Cleared with ``set``
    rather than reset with a token, which an async test's own context refuses.
    """
    from baselith.core.middleware.cost_control import _cost_context

    _cost_context.set(None)
    yield
    _cost_context.set(None)
