"""Claude Haiku 5.5 is priced by prompt length, and must be priced at all.

Haiku 5.5 publishes two rate cards chosen by the length of the request's
prompt: 0.10 / 0.50 USD per million tokens (input / output) for prompts of up to
100,000 tokens and 0.50 / 2.50 beyond. The prompt length counts every input
token, cache reads and cache writes included. A flat row cannot express that:
the cheap card under-charges a long prompt, which is the direction that lets a
run overspend a budget silently, and the dear card over-charges the usual short
turn five times over. An id with no row at all is billed at ``UNKNOWN_PRICE``
(100 USD/M), which aborted every Lith turn on Sonnet 5.5 until it had a row.
"""

import pytest

from baselith.core.models.pricing import (
    DEFAULT_PRICING,
    UNKNOWN_PRICE,
    ModelPrice,
    estimate_cost,
    get_price,
    is_priced,
)
from baselith.core.orchestration.limits import DEFAULT_BUDGET_USD

pytestmark = pytest.mark.unit

MODEL = "claude-haiku-5-5"
THRESHOLD = 100_000


def test_haiku_5_5_has_its_own_row() -> None:
    assert MODEL in DEFAULT_PRICING
    assert is_priced(MODEL)
    assert get_price(MODEL) is not UNKNOWN_PRICE


def test_the_short_prompt_card_is_the_headline_rate() -> None:
    """The flat fields other readers display are the up-to-100K card."""
    price = get_price(MODEL)

    assert price.input_usd_per_million == pytest.approx(0.10)
    assert price.output_usd_per_million == pytest.approx(0.50)
    assert price.effective_cache_read_usd_per_million == pytest.approx(0.01)
    assert price.effective_cache_write_usd_per_million == pytest.approx(0.125)
    assert price.long_prompt_threshold_tokens == THRESHOLD


def test_the_long_prompt_card_bills_the_published_rates() -> None:
    long_card = get_price(MODEL).long_prompt_price

    assert long_card is not None
    assert long_card.input_usd_per_million == pytest.approx(0.50)
    assert long_card.output_usd_per_million == pytest.approx(2.50)
    assert long_card.effective_cache_read_usd_per_million == pytest.approx(0.05)
    assert long_card.effective_cache_write_usd_per_million == pytest.approx(0.625)


def test_a_prompt_of_exactly_the_threshold_still_bills_the_short_card() -> None:
    cost = estimate_cost(MODEL, THRESHOLD, 1_000)

    assert cost == pytest.approx(THRESHOLD * 0.10 / 1e6 + 1_000 * 0.50 / 1e6)


def test_one_token_over_the_threshold_bills_the_whole_request_at_the_long_card() -> (
    None
):
    """Input and output both move to the dear card, not just the excess."""
    cost = estimate_cost(MODEL, THRESHOLD + 1, 1_000)

    assert cost == pytest.approx((THRESHOLD + 1) * 0.50 / 1e6 + 1_000 * 2.50 / 1e6)


def test_the_prompt_length_counts_cache_reads_and_writes() -> None:
    """A mostly-cached prompt is still a long prompt."""
    short_by_fresh_input_alone = estimate_cost(
        MODEL, 1_000, 0, cache_read_tokens=60_000, cache_write_tokens=40_000
    )

    assert short_by_fresh_input_alone == pytest.approx(
        1_000 * 0.50 / 1e6 + 60_000 * 0.05 / 1e6 + 40_000 * 0.625 / 1e6
    )


def test_the_batch_discount_halves_each_card() -> None:
    """Published batch prices: 0.05 / 0.25 up to 100K, 0.25 / 1.25 beyond."""
    short = estimate_cost(MODEL, 1_000_000 // 20, 1_000_000 // 40, batch=True)
    long = estimate_cost(MODEL, THRESHOLD + 1, 1_000, batch=True)

    assert short == pytest.approx(50_000 * 0.05 / 1e6 + 25_000 * 0.25 / 1e6)
    assert long == pytest.approx((THRESHOLD + 1) * 0.25 / 1e6 + 1_000 * 1.25 / 1e6)


def test_a_lith_turn_on_haiku_costs_a_fraction_of_a_cent() -> None:
    """The ~39.6k-token prompt of a Lith turn is well inside the short card."""
    cold = estimate_cost(MODEL, 0, 31, cache_write_tokens=39_600)

    assert cold == pytest.approx(39_600 * 0.125 / 1e6 + 31 * 0.50 / 1e6)
    assert cold < DEFAULT_BUDGET_USD


def test_a_row_without_a_tier_is_unchanged() -> None:
    """The tier is opt-in: every other row keeps pricing exactly as before."""
    flat = ModelPrice(2.0, 10.0)

    assert flat.long_prompt_price is None
    assert flat.estimate(500_000, 1_000) == pytest.approx(
        500_000 * 2.0 / 1e6 + 1_000 * 10.0 / 1e6
    )
