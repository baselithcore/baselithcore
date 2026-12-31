"""OpenAI Standard-tier rows, read from the vendor price list on 2026-12-22.

Before this pass the table held four OpenAI rows and every current model was
billed at ``UNKNOWN_PRICE`` (100 $/M), while ``gpt-4o`` and ``gpt-4o-mini``
derived their cache read as one tenth of input where the vendor charges half
(a five-fold under-charge on the cached part of a prompt). A dated id such as
``gpt-4o-2024-08-06`` matched no row at all.

Dated ids are exact rows, not a suffix rule. Snapshots of one family have been
priced apart (``gpt-4o-2024-05-13`` charged twice the input rate of
``gpt-4o-2024-08-06``), so a rule that priced any dated id as its alias would
under-estimate in the direction a budget gate cannot see.

The tables below are the reading of the page, not a derivation: they are the
regression pin, so a row cannot drift without someone re-reading the page.
"""

import pytest

from baselith.core.models.pricing import (
    DEFAULT_PRICING,
    UNKNOWN_PRICE,
    estimate_cost,
    get_price,
    is_priced,
)

pytestmark = pytest.mark.unit

LONG_CONTEXT_TOKENS = 272_000

#: (input, cached input, output) per 1M tokens up to 272,000 input tokens. A
#: ``None`` cached rate is the dash the page shows for the pro models.
SHORT = {
    "gpt-6.3-astra": (8.0, 0.40, 40.0),
    "gpt-6.2-astra": (8.0, 0.40, 40.0),
    "gpt-6-astra": (10.0, 1.00, 50.0),
    "gpt-6.2-sol": (2.0, 0.10, 10.0),
    "gpt-6.1-sol": (2.0, 0.10, 10.0),
    "gpt-6-sol": (2.0, 0.20, 10.0),
    "gpt-6.1-terra": (1.0, 0.05, 5.0),
    "gpt-6-luna": (0.10, 0.01, 0.50),
    "gpt-5.6-sol": (5.0, 0.50, 30.0),
    "gpt-5.6-terra": (2.0, 0.20, 12.0),
    "gpt-5.6-luna": (0.20, 0.02, 1.20),
    "gpt-5.5": (5.0, 0.50, 30.0),
    "gpt-5.5-pro": (30.0, None, 180.0),
    "gpt-5.4": (2.5, 0.25, 15.0),
    "gpt-5.4-pro": (30.0, None, 180.0),
    "gpt-5.4-mini": (0.75, 0.075, 4.5),
    "gpt-5.4-nano": (0.20, 0.02, 1.25),
    "gpt-5.2": (1.75, 0.175, 14.0),
    "gpt-5.2-pro": (21.0, None, 168.0),
    "gpt-5.1": (1.25, 0.125, 10.0),
    "gpt-4.1": (2.0, 0.50, 8.0),
    "gpt-4.1-mini": (0.40, 0.10, 1.60),
    "gpt-4o": (2.5, 1.25, 10.0),
    "gpt-4o-mini": (0.15, 0.075, 0.60),
}

#: The Long card, for the models that publish one: the whole request, output
#: included, moves to it above 272,000 input tokens.
LONG = {
    "gpt-6.3-astra": (16.0, 0.80, 60.0),
    "gpt-6.2-astra": (16.0, 0.80, 60.0),
    "gpt-6-astra": (20.0, 2.00, 75.0),
    "gpt-6.2-sol": (4.0, 0.20, 15.0),
    "gpt-6.1-sol": (4.0, 0.20, 15.0),
    "gpt-6-sol": (4.0, 0.40, 15.0),
    "gpt-6.1-terra": (2.0, 0.10, 7.5),
    "gpt-6-luna": (0.20, 0.02, 0.75),
    "gpt-5.6-sol": (10.0, 1.00, 45.0),
    "gpt-5.6-terra": (4.0, 0.40, 18.0),
    "gpt-5.6-luna": (0.40, 0.04, 1.80),
    "gpt-5.5": (10.0, 1.00, 45.0),
    "gpt-5.5-pro": (60.0, None, 270.0),
    "gpt-5.4": (5.0, 0.50, 22.5),
    "gpt-5.4-pro": (60.0, None, 270.0),
}


def _assert_card(price, card):
    """*price* carries *card*; a ``None`` cached rate is left to the default."""
    rate_in, cached, rate_out = card
    assert price.input_usd_per_million == pytest.approx(rate_in)
    assert price.output_usd_per_million == pytest.approx(rate_out)
    if cached is None:
        assert price.cache_read_usd_per_million is None
    else:
        assert price.cache_read_usd_per_million == pytest.approx(cached)


@pytest.mark.parametrize(("model", "card"), SHORT.items())
def test_a_row_carries_the_published_standard_card(model, card):
    _assert_card(get_price(model), card)
    assert is_priced(model)


@pytest.mark.parametrize("model", SHORT)
def test_a_row_bills_the_long_card_only_where_the_page_shows_one(model):
    price = get_price(model)

    if model in LONG:
        assert price.long_prompt_threshold_tokens == LONG_CONTEXT_TOKENS
        assert price.long_prompt_price is not None
        _assert_card(price.long_prompt_price, LONG[model])
    else:
        assert price.long_prompt_threshold_tokens is None
        assert price.long_prompt_price is None


def test_the_threshold_is_the_last_token_of_the_short_card():
    price = get_price("gpt-5.5")

    assert price.estimate(LONG_CONTEXT_TOKENS, 1_000) == pytest.approx(
        (LONG_CONTEXT_TOKENS * 5.0 + 1_000 * 30.0) / 1e6
    )
    # One token over, and the output moves to the Long card with it.
    assert price.estimate(LONG_CONTEXT_TOKENS + 1, 1_000) == pytest.approx(
        ((LONG_CONTEXT_TOKENS + 1) * 10.0 + 1_000 * 45.0) / 1e6
    )


def test_cached_input_counts_toward_the_long_threshold():
    price = get_price("gpt-5.5")

    cost = price.estimate(100_000, 0, cache_read_tokens=LONG_CONTEXT_TOKENS - 99_999)

    assert cost == pytest.approx(
        (100_000 * 10.0 + (LONG_CONTEXT_TOKENS - 99_999) * 1.0) / 1e6
    )


@pytest.mark.parametrize("model", ["gpt-5.5", "gpt-4o", "gpt-6-luna"])
def test_batch_is_half_price_on_both_cards(model):
    price = get_price(model)

    for prompt in (1_000, LONG_CONTEXT_TOKENS + 1):
        assert price.estimate(prompt, 500, batch=True) == pytest.approx(
            0.5 * price.estimate(prompt, 500)
        )


class TestTheCacheReadIsThePublishedRateNotATenth:
    def test_gpt_4o_and_4o_mini_bill_a_cache_read_at_half_of_input(self):
        for model, derived in (("gpt-4o", 0.25), ("gpt-4o-mini", 0.015)):
            price = get_price(model)

            assert price.effective_cache_read_usd_per_million == pytest.approx(
                price.input_usd_per_million / 2
            )
            assert price.effective_cache_read_usd_per_million > derived

    def test_a_well_cached_gpt_4o_turn_costs_what_the_page_says(self):
        cost = estimate_cost("gpt-4o", 200, 500, cache_read_tokens=20_000)

        assert cost == pytest.approx((200 * 2.5 + 500 * 10.0 + 20_000 * 1.25) / 1e6)

    def test_the_pro_models_keep_the_derived_default(self):
        for model in ("gpt-5.5-pro", "gpt-5.4-pro", "gpt-5.2-pro"):
            assert get_price(model).cache_read_usd_per_million is None


@pytest.mark.parametrize(
    ("snapshot", "alias"),
    [
        ("gpt-4o-2024-08-06", "gpt-4o"),
        ("gpt-4o-mini-2024-07-18", "gpt-4o-mini"),
        ("gpt-4.1-2025-04-14", "gpt-4.1"),
        ("gpt-4.1-mini-2025-04-14", "gpt-4.1-mini"),
        ("GPT-4o-2024-08-06", "gpt-4o"),
    ],
)
def test_the_dated_ids_the_fine_tuning_list_names_bill_as_their_alias(snapshot, alias):
    assert get_price(snapshot) is DEFAULT_PRICING[alias]
    assert is_priced(snapshot)


@pytest.mark.parametrize(
    "model",
    [
        # A fine-tune is billed on its own card, never its base model's.
        "ft:gpt-4o-mini-2024-07-18:acme::abc123",
        # Any other dated id stays visible: the snapshot of the same family that
        # was priced apart is the reason no suffix rule exists.
        "gpt-4o-2024-05-13",
        "gpt-4o-2024-11-20",
        "gpt-5.5-2026-04-23",
        "gpt-5.4-mini-2026-03-17",
        "gpt-5.5-pro-2026-04-23",
        # A suffix that is not a date is a different model, so it stays visible.
        "gpt-5.5-turbo",
        "gpt-5.5-pro-max",
        "gpt-5.7",
        "gpt-4o-audio-preview",
        "gpt-5.5-cyber",
        "gpt-6.2-astra-law",
        "chat-latest",
        # A malformed date is not a date.
        "gpt-4o-2024-8-6",
    ],
)
def test_an_unlisted_openai_id_stays_unpriced(model):
    assert get_price(model) is UNKNOWN_PRICE
    assert not is_priced(model)


def test_a_pro_model_never_borrows_its_cheaper_sibling():
    assert get_price("gpt-5.5-pro") is not get_price("gpt-5.5")
    assert get_price("gpt-5.5-pro").input_usd_per_million == pytest.approx(30.0)
