"""Opus 5.5 / Fable 5.2 / Mythos 5.2 rows, the Mythos 5.1 cache read, and ids
decorated by a partner platform.

Without a row, ``claude-opus-5-5`` was billed at ``UNKNOWN_PRICE`` (100 $/M).
``get_price`` also did an exact dictionary lookup while the capability table
normalised ids, so Bedrock's ``us.anthropic.claude-opus-5-v1:0`` resolved to a
capability row but to ``UNKNOWN_PRICE`` — every call through Bedrock or Vertex
billed at the punitive rate.
"""

import pytest

from baselith.core.models.pricing import (
    DEFAULT_PRICING,
    PRICING_AS_OF,
    UNKNOWN_PRICE,
    ModelPrice,
    get_price,
    is_priced,
    normalise_model_id,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("model", "rates"),
    [
        ("claude-opus-5-6", (4.0, 20.0, 0.20)),
        ("claude-sonnet-5-6", (2.0, 10.0, 0.10)),
        ("claude-opus-5-5", (4.0, 20.0, 0.20)),
        ("claude-fable-5-2", (8.0, 40.0, 0.20)),
        ("claude-mythos-5-2", (8.0, 40.0, 0.20)),
        ("claude-mythos-5-1", (10.0, 50.0, 0.25)),
    ],
)
def test_published_rates(model, rates):
    price = get_price(model)
    assert model in DEFAULT_PRICING
    assert (
        price.input_usd_per_million,
        price.output_usd_per_million,
        price.effective_cache_read_usd_per_million,
    ) == pytest.approx(rates)
    # Cache writes are 1.25x input (5-minute) and batch is 0.5x everywhere.
    assert price.effective_cache_write_usd_per_million == pytest.approx(1.25 * rates[0])
    assert price.batch_multiplier == pytest.approx(0.5)


def test_pricing_snapshot_date_is_the_source_table():
    assert PRICING_AS_OF == "2026-12-22"


@pytest.mark.parametrize(
    ("decorated", "bare"),
    [
        ("us.anthropic.claude-opus-5-v1:0", "claude-opus-5"),
        ("anthropic.claude-sonnet-5-5-v1:0", "claude-sonnet-5-5"),
        ("eu.anthropic.claude-haiku-4-5-20251001-v1:0", "claude-haiku-4-5"),
        ("claude-opus-4-6@20250514", "claude-opus-4-6"),
        ("claude-haiku-4-5-20251001", "claude-haiku-4-5"),
        ("Claude-Fable-5-1", "claude-fable-5-1"),
        ("global.anthropic.claude-opus-5-5-v1:0", "claude-opus-5-5"),
    ],
)
def test_a_decorated_id_prices_as_its_bare_row(decorated, bare):
    assert get_price(decorated) is DEFAULT_PRICING[bare]
    assert is_priced(decorated)


@pytest.mark.parametrize(
    "model",
    [
        # A new minor release is a new model, not a dated snapshot of the
        # shorter row: it must stay visible as unpriced.
        "claude-sonnet-5-7",
        "us.anthropic.claude-opus-5-9-v1:0",
        "claude-opus-5-latest",
        "nonexistent-model",
        # A non-Claude id gets no prefix guessing either.
        "gpt-4o-audio-preview",
    ],
)
def test_an_unlisted_model_stays_unpriced(model):
    assert get_price(model) is UNKNOWN_PRICE
    assert not is_priced(model)


def test_an_explicit_row_for_a_partner_id_wins():
    partner = ModelPrice(6.0, 30.0)
    table = {**DEFAULT_PRICING, "us.anthropic.claude-opus-5-v1:0": partner}

    assert get_price("us.anthropic.claude-opus-5-v1:0", table=table) is partner


def test_the_capability_table_shares_the_normaliser():
    from baselith.core.services.llm import model_capabilities

    assert model_capabilities._normalise is normalise_model_id
    assert normalise_model_id("us.anthropic.claude-opus-5-v1:0") == (
        "claude-opus-5-v1:0"
    )
