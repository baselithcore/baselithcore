"""Gemini price rows: the live text models, the long-prompt band, the fallback.

The table used to carry two Gemini rows, both for models Google shut down on
2026-12-01, so every live Gemini id billed at ``UNKNOWN_PRICE`` (100 $/M each
way) and a tenant or per-run budget aborted on the first call. The rates below
are the Standard-tier list prices on
https://ai.google.dev/gemini-api/docs/pricing as read on 2026-12-20 (output
includes thinking tokens), and the routing of the retired ids comes from
https://ai.google.dev/gemini-api/docs/deprecations.
"""

from __future__ import annotations

import pytest

from baselith.core.models.pricing import (
    DEFAULT_PRICING,
    UNKNOWN_PRICE,
    estimate_cost,
    get_price,
    is_priced,
)
from baselith.core.quotas import cost_enforcement as ce_mod
from baselith.core.quotas.cost_enforcement import (
    UnknownModelCostRejected,
    llm_call_cost_usd,
)

pytestmark = pytest.mark.unit

#: model -> (input, output, cache read), USD per 1M tokens.
PUBLISHED = {
    "gemini-4-carbon": (4.0, 20.0, 0.20),
    "gemini-4-neon": (3.0, 15.0, 0.15),
    "gemini-4-hydrogen": (1.5, 7.5, 0.075),
    "gemini-helium": (1.5, 7.5, 0.075),
    # Standing rate from 2027-01-01; half of it until 2026-12-31.
    "gemini-3.8-flash": (1.5, 7.5, 0.15),
    "gemini-3.6-flash": (1.5, 7.5, 0.15),
    "gemini-3.5-flash-lite": (0.30, 2.50, 0.03),
    "gemini-3.1-flash-lite": (0.25, 1.50, 0.025),
    "gemini-3.1-pro-preview": (2.0, 12.0, 0.20),
    "gemini-3.1-pro-preview-customtools": (2.0, 12.0, 0.20),
    "gemini-3-flash-preview": (0.50, 3.0, 0.05),
    "gemini-2.5-flash-lite": (0.10, 0.40, 0.01),
}


@pytest.mark.parametrize(("model", "rates"), PUBLISHED.items())
def test_published_standard_rates(model, rates) -> None:
    price = get_price(model)

    assert is_priced(model)
    assert price is not UNKNOWN_PRICE
    assert (
        price.input_usd_per_million,
        price.output_usd_per_million,
        price.effective_cache_read_usd_per_million,
    ) == pytest.approx(rates)


@pytest.mark.parametrize("model", ["gemini-4-carbon", "gemini-4-neon"])
def test_gemini_4_cache_reads_are_not_the_derived_tenth(model) -> None:
    """Gemini 4 bills a cache read at 0.05x input; deriving 0.1x would double it."""
    price = get_price(model)

    assert price.cache_read_usd_per_million is not None
    assert price.effective_cache_read_usd_per_million == pytest.approx(
        0.05 * price.input_usd_per_million
    )


@pytest.mark.parametrize(
    "model",
    [m for m in PUBLISHED if not m.startswith("gemini-4") and m != "gemini-helium"],
)
def test_gemini_3_and_2_5_cache_reads_are_a_tenth_of_input(model) -> None:
    price = get_price(model)

    assert price.effective_cache_read_usd_per_million == pytest.approx(
        0.1 * price.input_usd_per_million
    )


def test_every_gemini_row_names_its_cache_read_rate() -> None:
    gemini = {k: v for k, v in DEFAULT_PRICING.items() if k.startswith("gemini-")}

    assert gemini
    assert all(row.cache_read_usd_per_million is not None for row in gemini.values())


class TestLongPromptBand:
    """Gemini 3.1 Pro Preview: a second card above 200,000 prompt tokens."""

    MODEL = "gemini-3.1-pro-preview"

    def test_up_to_the_threshold_is_the_cheap_card(self) -> None:
        # Exactly 200,000 prompt tokens still bills the cheap card.
        cost = estimate_cost(self.MODEL, 200_000, 1_000)

        assert cost == pytest.approx((200_000 * 2.0 + 1_000 * 12.0) / 1e6)

    def test_over_the_threshold_the_whole_request_moves_to_the_dear_card(self) -> None:
        cost = estimate_cost(self.MODEL, 200_001, 1_000)

        assert cost == pytest.approx((200_001 * 4.0 + 1_000 * 18.0) / 1e6)

    def test_cache_reads_count_toward_the_prompt_length(self) -> None:
        cost = estimate_cost(self.MODEL, 1_000, 500, cache_read_tokens=250_000)

        # 251,000 prompt tokens: dear card, cache read at 0.40.
        assert cost == pytest.approx((1_000 * 4.0 + 500 * 18.0 + 250_000 * 0.40) / 1e6)

    def test_the_custom_tools_id_prices_the_same(self) -> None:
        assert get_price(f"{self.MODEL}-customtools") == get_price(self.MODEL)
        assert estimate_cost(f"{self.MODEL}-customtools", 300_000, 10) == pytest.approx(
            estimate_cost(self.MODEL, 300_000, 10)
        )

    def test_the_other_gemini_rows_are_flat(self) -> None:
        for model in PUBLISHED:
            if model.startswith("gemini-3.1-pro-preview"):
                continue
            assert get_price(model).long_prompt_price is None


class TestMeteredUsagePricesThinkingAndTheCache:
    def test_thinking_tokens_bill_as_output_and_cache_reads_at_the_cache_rate(
        self,
    ) -> None:
        # What ``usage_from_gemini`` makes of 1000 prompt tokens (400 cached),
        # 200 answer + 300 thinking tokens and 50 tool-use prompt tokens.
        metered = estimate_cost("gemini-3.8-flash", 650, 500, cache_read_tokens=400)
        # The prompt-plus-candidates figure the provider used to report.
        unmetered = estimate_cost("gemini-3.8-flash", 1_000, 200)

        assert metered == pytest.approx((650 * 1.5 + 500 * 7.5 + 400 * 0.15) / 1e6)
        assert metered > unmetered


class TestRetiredIdsBillAtTheirReplacement:
    """Shut down on 2026-12-01; requests route to the replacement's rates."""

    def test_2_5_pro_bills_as_3_8_flash(self) -> None:
        assert get_price("gemini-2.5-pro") == get_price("gemini-3.8-flash")

    def test_2_5_flash_bills_as_3_5_flash_lite(self) -> None:
        assert get_price("gemini-2.5-flash") == get_price("gemini-3.5-flash-lite")

    def test_2_5_flash_lite_is_not_retired_and_has_its_own_row(self) -> None:
        assert get_price("gemini-2.5-flash-lite") != get_price("gemini-2.5-flash")


def test_the_retired_argon_id_bills_at_the_rate_the_page_names() -> None:
    """Routed to Carbon on 2026-12-15 "at Gemini Carbon rates" (deprecations)."""
    assert get_price("gemini-4-argon") is DEFAULT_PRICING["gemini-4-carbon"]
    assert is_priced("gemini-4-argon") is True


@pytest.fixture
def isolated_policy(monkeypatch):
    ce_mod._warned_unknown_model_ids.clear()
    monkeypatch.setattr(ce_mod, "_unknown_model_cost_config", None)
    monkeypatch.delenv("BASELITH_UNKNOWN_MODEL_COST_POLICY", raising=False)
    yield
    ce_mod._warned_unknown_model_ids.clear()


#: Gemini ids with no row. Each is a distinct, real or plausible id that a
#: neighbouring row must NOT price: a missing row has to stay visible.
UNPRICED = [
    "gemini-2.0-flash",  # shut down 2026-06-01; no routed rate is published
    "gemini-2.0-flash-lite",
    "gemini-3.7-flash",  # routes to 3.8 Flash, rate not stated
    "gemini-3.1-flash-lite-preview",  # a suffix is a different model
    "gemini-3.8-flash-8b",
    "gemini-3.1-pro-preview-customtools-2",
    "gemini-5-unreleased",
    "gemini-3.8-flash-tts",  # not a text model: its own price card
]


class TestAnIdWithoutARowIsVisibleNotBorrowed:
    @pytest.mark.parametrize("model", UNPRICED)
    def test_it_has_no_row_and_prices_as_unknown(self, model) -> None:
        assert model not in DEFAULT_PRICING
        assert is_priced(model) is False
        assert get_price(model) is UNKNOWN_PRICE

    @pytest.mark.parametrize("model", UNPRICED)
    def test_the_default_policy_charges_the_punitive_price(
        self, model, isolated_policy
    ) -> None:
        cost = llm_call_cost_usd(model, 1_000, 500)

        assert cost == pytest.approx(UNKNOWN_PRICE.estimate(1_000, 500))
        assert cost == pytest.approx((1_000 * 100.0 + 500 * 100.0) / 1e6)

    def test_the_reject_policy_refuses_it(self, isolated_policy, monkeypatch) -> None:
        monkeypatch.setenv("BASELITH_UNKNOWN_MODEL_COST_POLICY", "reject")

        with pytest.raises(UnknownModelCostRejected):
            llm_call_cost_usd("gemini-2.0-flash", 10, 10)

    def test_a_priced_gemini_model_never_reaches_the_policy(
        self, isolated_policy, monkeypatch
    ) -> None:
        monkeypatch.setenv("BASELITH_UNKNOWN_MODEL_COST_POLICY", "reject")

        cost = llm_call_cost_usd("gemini-3.8-flash", 1_000, 500)

        assert cost == pytest.approx((1_000 * 1.5 + 500 * 7.5) / 1e6)


@pytest.mark.parametrize("model", ["gemini-3.8-flash", "gemini-4-argon"])
def test_the_api_resource_prefix_names_the_same_model(model) -> None:
    """The Gemini API accepts ``models/<id>``; the price must not depend on it."""
    assert is_priced(f"models/{model}") is True
    assert get_price(f"models/{model}") == get_price(model)


def test_the_resource_prefix_does_not_invent_a_row() -> None:
    assert is_priced("models/gemini-2.0-flash") is False
