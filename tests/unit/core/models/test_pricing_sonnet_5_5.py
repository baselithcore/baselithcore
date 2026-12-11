"""Claude Sonnet 5.5 must be priced, not billed as an unknown model.

An id with no row in ``DEFAULT_PRICING`` is charged ``UNKNOWN_PRICE`` — a
deliberately punitive 100 $/M that exists to make a *missing vendor row*
visible. Pointing the Lith assistant at ``claude-sonnet-5-5`` hit exactly that:
the first model call of a turn writes its ~39.6k-token prompt into the cache,
which at the unknown rate (125 $/M for a cache write) was booked at $4.95
against the $0.50 per-run ``LoopLimits.budget_usd`` cap. Every turn died with
``BudgetExceededError`` after its first model call and the user only ever saw
"Non sono riuscito a rispondere adesso".
"""

import pytest

from baselith.core.models.pricing import (
    DEFAULT_PRICING,
    UNKNOWN_PRICE,
    estimate_cost,
    get_price,
    is_priced,
)
from baselith.core.orchestration.limits import DEFAULT_BUDGET_USD

pytestmark = pytest.mark.unit

MODEL = "claude-sonnet-5-5"

#: The prompt of the production turn that failed (``lith_turn_stages``:
#: ``prompt_in`` 39601 of which ``prompt_cached`` 39597).
PROMPT_TOKENS = 39_600


def test_sonnet_5_5_has_its_own_row() -> None:
    """The id is in the table, so the unknown-model policy never applies."""
    assert MODEL in DEFAULT_PRICING
    assert is_priced(MODEL)
    assert get_price(MODEL) is not UNKNOWN_PRICE


def test_sonnet_5_5_bills_the_published_rates() -> None:
    """$2 in / $10 out per million tokens, cache reads at $0.10."""
    price = get_price(MODEL)

    assert price.input_usd_per_million == pytest.approx(2.0)
    assert price.output_usd_per_million == pytest.approx(10.0)
    assert price.effective_cache_read_usd_per_million == pytest.approx(0.10)


def test_a_cold_cache_lith_turn_stays_inside_the_default_run_budget() -> None:
    """First call of a turn: the whole prompt is written to the cache."""
    cost = estimate_cost(
        MODEL, input_tokens=0, output_tokens=31, cache_write_tokens=PROMPT_TOKENS
    )

    assert cost == pytest.approx(0.0994, abs=1e-3)
    assert cost < DEFAULT_BUDGET_USD


def test_a_warm_cache_lith_iteration_costs_cents_not_dollars() -> None:
    """Later calls of the turn read the prompt back from the cache."""
    cost = estimate_cost(
        MODEL, input_tokens=4, output_tokens=27, cache_read_tokens=PROMPT_TOKENS - 3
    )

    assert cost < 0.01


def test_the_unknown_price_would_have_aborted_that_turn() -> None:
    """Pin the failure: the same cold call at ``UNKNOWN_PRICE`` is ~$4.95."""
    cost = UNKNOWN_PRICE.estimate(0, 31, cache_write_tokens=PROMPT_TOKENS)

    assert cost == pytest.approx(4.95, abs=0.01)
    assert cost > DEFAULT_BUDGET_USD
