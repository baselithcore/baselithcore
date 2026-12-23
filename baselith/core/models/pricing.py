"""
LLM pricing table and cost estimation.

Cost-aware model selection requires up-to-date prices. Prices are encoded
as a data table here rather than scattered through business code so a
quarterly refresh is a single PR.

Prices are expressed in USD per 1M tokens. The table covers the most
common production models; unknown models fall back to ``UNKNOWN_PRICE``
to make missing entries visible (cost looks suspiciously high until
patched).

Beyond the base input/output rate, ``ModelPrice`` also carries the two
tiers Anthropic (and most vendors) bill for prompt caching plus a batch
discount:

- **cache read** — tokens served from a previous cache write. Defaults to
  0.1x the input rate when not given explicitly.
- **cache write** — tokens written into the cache for the first time.
  Defaults to 1.25x the input rate when not given explicitly.
- **batch** — the Message Batches API discount, applied uniformly to the
  whole estimate (input, output and cache tiers alike) when ``batch=True``.
- **long prompt** — a few models publish a second rate card for requests whose
  prompt is longer than a threshold (Claude Haiku 5.5: over 100,000 tokens).
  The prompt length counts every input token — fresh, cache read and cache
  write — and the whole request, output included, moves to the dearer card.

Treat this table as a default. There is no configuration hook yet: the
framework's own call sites (tenant cost enforcement, the per-request budget,
routing) all read :data:`DEFAULT_PRICING`. To price with negotiated rates in
your own code, pass ``table=`` to :func:`estimate_cost` or :func:`get_price`.
A hosted model with no row is billed at :data:`UNKNOWN_PRICE` on purpose.

Rows are keyed by the bare first-party id. A decorated spelling of the same
model — Bedrock's ``us.anthropic.claude-opus-5-v1:0``, Vertex's
``claude-opus-5@20260101``, a dated snapshot ``claude-haiku-4-5-20251001`` —
resolves to that row (see :func:`get_price`). The rows are first-party list
prices: a partner platform (Bedrock, Vertex) can bill differently, so a
deployment served there should pass a ``table=`` carrying its real rates.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

# Derived-default multipliers used when a model does not specify its own
# cache read/write rate. See the Global Constraints: "Cache read ~= 0.1x
# input, cache write ~= 1.25x input".
_DEFAULT_CACHE_READ_MULTIPLIER: Final[float] = 0.1
_DEFAULT_CACHE_WRITE_MULTIPLIER: Final[float] = 1.25


@dataclass(frozen=True)
class ModelPrice:
    """Per-1M-token cost in USD for a single model.

    Args:
        input_usd_per_million: Standard input token rate.
        output_usd_per_million: Standard output token rate.
        cache_read_usd_per_million: Rate for tokens read from cache. ``None``
            (the default) derives ``0.1 * input_usd_per_million``.
        cache_write_usd_per_million: Rate for tokens written to cache.
            ``None`` (the default) derives ``1.25 * input_usd_per_million``.
        batch_multiplier: Multiplier applied to the whole estimate when a
            call is priced via ``estimate(..., batch=True)``. Defaults to
            0.5 (the Anthropic Message Batches API discount).
        long_prompt_threshold_tokens: A prompt longer than this many tokens
            (fresh input plus cache reads plus cache writes) is priced with
            :attr:`long_prompt_price`. ``None`` (the default) means a single
            rate card.
        long_prompt_price: The rate card for a prompt over the threshold. It
            carries its own cache rates and batch multiplier and is itself
            flat. The fields above are always the *up-to-threshold* card, so
            a reader that shows one flat rate shows the cheap one.
    """

    input_usd_per_million: float
    output_usd_per_million: float
    cache_read_usd_per_million: float | None = None
    cache_write_usd_per_million: float | None = None
    batch_multiplier: float = 0.5
    long_prompt_threshold_tokens: int | None = None
    long_prompt_price: ModelPrice | None = None

    @property
    def effective_cache_read_usd_per_million(self) -> float:
        """Cache-read rate: the explicit value, or 0.1x input when unset."""
        if self.cache_read_usd_per_million is not None:
            return self.cache_read_usd_per_million
        return self.input_usd_per_million * _DEFAULT_CACHE_READ_MULTIPLIER

    @property
    def effective_cache_write_usd_per_million(self) -> float:
        """Cache-write rate: the explicit value, or 1.25x input when unset."""
        if self.cache_write_usd_per_million is not None:
            return self.cache_write_usd_per_million
        return self.input_usd_per_million * _DEFAULT_CACHE_WRITE_MULTIPLIER

    def estimate(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        *,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        batch: bool = False,
    ) -> float:
        """Return USD cost for a single call with the given token counts.

        Args:
            prompt_tokens: Non-cached input tokens.
            completion_tokens: Output tokens.
            cache_read_tokens: Tokens served from a prompt-cache hit, billed
                at :attr:`effective_cache_read_usd_per_million`.
            cache_write_tokens: Tokens newly written into the prompt cache,
                billed at :attr:`effective_cache_write_usd_per_million`.
            batch: Whether this call was priced via the batch API; the whole
                total is scaled by :attr:`batch_multiplier`.
        """
        for tokens in (
            prompt_tokens,
            completion_tokens,
            cache_read_tokens,
            cache_write_tokens,
        ):
            if tokens < 0:
                raise ValueError("token counts must be non-negative")
        if (
            self.long_prompt_price is not None
            and self.long_prompt_threshold_tokens is not None
            and prompt_tokens + cache_read_tokens + cache_write_tokens
            > self.long_prompt_threshold_tokens
        ):
            return self.long_prompt_price.estimate(
                prompt_tokens,
                completion_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                batch=batch,
            )
        total = (
            prompt_tokens * self.input_usd_per_million
            + completion_tokens * self.output_usd_per_million
            + cache_read_tokens * self.effective_cache_read_usd_per_million
            + cache_write_tokens * self.effective_cache_write_usd_per_million
        ) / 1_000_000.0
        return total * self.batch_multiplier if batch else total


UNKNOWN_PRICE: Final[ModelPrice] = ModelPrice(
    input_usd_per_million=100.0,
    output_usd_per_million=100.0,
)

#: Zero rate for a model served by a local provider.
LOCAL_PRICE: Final[ModelPrice] = ModelPrice(0.0, 0.0)

#: Providers whose tokens carry no marginal dollar cost. Self-hosted inference
#: is capacity-bound (GPU seconds, VRAM, a queue), not price-bound, so billing
#: it through the unknown-model policy charges ``UNKNOWN_PRICE`` — a
#: deliberately punitive 100 $/M that exists to make a *missing vendor row*
#: visible. Applied to a local model it invents spend that never happened, and
#: a per-run or per-tenant budget aborts on it. Local models are priced at zero
#: instead, and their real cost is watched as tokens, not dollars.
LOCAL_PROVIDERS: Final[frozenset[str]] = frozenset({"ollama", "vllm"})


def is_local_model_id(model_id: str) -> bool:
    """Whether *model_id* names a model served by a local provider.

    Local ids are namespaced (``ollama/llama3.2``) because a bare tag carries
    no vendor: ``llama3.2`` costs nothing served locally and bills behind a
    hosted gateway. Use :func:`qualified_model_id` to build one.
    """
    return any(model_id.startswith(f"{provider}/") for provider in LOCAL_PROVIDERS)


def qualified_model_id(provider: str | None, model: str) -> str:
    """The pricing-table key for *model* as served by *provider*.

    Local providers get their model namespaced; hosted providers keep the bare
    id their pricing rows are keyed by. Idempotent, so a caller may apply it to
    an id that is already qualified.

    Args:
        provider: The provider that actually served the call, or ``None``.
        model: The model id the provider was asked for.

    Returns:
        ``"<provider>/<model>"`` for a local provider, else ``model``.
    """
    if not provider or provider not in LOCAL_PROVIDERS:
        return model
    prefix = f"{provider}/"
    return model if model.startswith(prefix) else f"{prefix}{model}"


# Date of the most recent vendor price table DEFAULT_PRICING was checked
# against, for consumers (e.g. dashboards) to display. It is NOT a full
# re-verification of every row. The 2026-12-22 pass re-read the Google rows and
# the OpenAI Standard text list; claude-opus-5-6 and claude-sonnet-5-6 were read
# on 2026-12-23. The 2026-11-03 pass covered claude-opus-5-5, claude-fable-5-2,
# claude-mythos-5-2, the claude-mythos-5-1 cache read, claude-sonnet-5-5 and
# claude-haiku-5-5 (plus the cache-write / batch multipliers). The other
# Anthropic rows date from 2026-09-13; no pass covers gpt-5.
PRICING_AS_OF: Final[str] = "2026-12-22"

# Google Gemini rate cards shared by several ids below. Standard tier, paid,
# USD per 1M tokens, read from https://ai.google.dev/gemini-api/docs/pricing on
# 2026-12-20 and 2026-12-22; the page lists one card per model and its output
# rate already includes thinking tokens. Only generateContent text models are
# listed. Notes that apply to every Google row:
#
# * Cache reads are named explicitly: Gemini 4 bills them at 0.05x input and
#   the Gemini 3 / 2.5 text rows at 0.1x, so no row leans on a derivation.
# * Cache writes keep the derived default and nothing reads it: the API's usage
#   metadata has no cache-write bucket (explicit caching bills storage by the
#   token-hour, not modelled). Gemini 4 bills cache writes at 1.25x input from
#   2027-01-12, which is that same default.
# * Batch and Flex are half the Standard rates, which is the default
#   ``batch_multiplier``. Priority is dearer and is not modelled.
# * Rows with an audio input rate (gemini-3.1-flash-lite, gemini-3-flash-preview,
#   gemini-2.5-flash-lite) carry the text / image / video rate; audio prompt
#   tokens are not reported apart, so an audio-heavy prompt is under-estimated.
# * gemini-3.8-flash and gemini-3.6-flash are half price through 2026-12-31
#   (0.75 / 3.75, cache read 0.075); the rows carry the standing rate from
#   2027-01-01, over-stating the last days of 2026: the safe side of a budget gate.
_GEMINI_4_CARBON = ModelPrice(4.0, 20.0, cache_read_usd_per_million=0.20)
_GEMINI_FLASH = ModelPrice(1.50, 7.50, cache_read_usd_per_million=0.15)
_GEMINI_FLASH_LITE_3_5 = ModelPrice(0.30, 2.50, cache_read_usd_per_million=0.03)
# Prompts over 200,000 tokens bill the whole request on the second card.
_GEMINI_PRO_3_1 = ModelPrice(
    2.0,
    12.0,
    cache_read_usd_per_million=0.20,
    long_prompt_threshold_tokens=200_000,
    long_prompt_price=ModelPrice(4.0, 18.0, cache_read_usd_per_million=0.40),
)


# OpenAI rate cards, Standard tier, USD per 1M tokens, read on 2026-12-22 from
# https://developers.openai.com/api/docs/pricing by two independent readers who
# agreed on every figure. A request over 272,000 input tokens (cached counted)
# bills ALL its tokens on the Long card. Batch and Flex are half price (the
# default ``batch_multiplier``); Fast, Ultrafast and regional processing (+10%)
# are not modelled, so those calls are under-estimated. The pro models show a
# dash for cached input and keep the derived default. Cyber, law, healthcare and
# rosalind configs, ``chat-latest`` and fine-tunes (``ft:``) have no row.
def _openai_card(
    short: tuple[float, float | None, float],
    long: tuple[float, float | None, float] | None = None,
) -> ModelPrice:
    """A Standard-tier card from ``(input, cached input, output)`` per card."""
    if long is None:
        return ModelPrice(short[0], short[2], cache_read_usd_per_million=short[1])
    return ModelPrice(
        short[0],
        short[2],
        cache_read_usd_per_million=short[1],
        long_prompt_threshold_tokens=272_000,
        long_prompt_price=_openai_card(long),
    )


_GPT_6_ASTRA = _openai_card((8.0, 0.40, 40.0), (16.0, 0.80, 60.0))
_GPT_6_SOL = _openai_card((2.0, 0.10, 10.0), (4.0, 0.20, 15.0))
_GPT_5_5 = _openai_card((5.0, 0.50, 30.0), (10.0, 1.00, 45.0))
_GPT_PRO = _openai_card((30.0, None, 180.0), (60.0, None, 270.0))
_GPT_4_1 = _openai_card((2.0, 0.50, 8.0))
_GPT_4_1_MINI = _openai_card((0.40, 0.10, 1.60))
_GPT_4O = _openai_card((2.5, 1.25, 10.0))
_GPT_4O_MINI = _openai_card((0.15, 0.075, 0.60))

DEFAULT_PRICING: Final[Mapping[str, ModelPrice]] = {
    # Anthropic ($/1M tokens, input/output), first-party list prices. Cache
    # read/write use the derived defaults (0.1x / 1.25x input) unless the row
    # names its own rate; batch uses the derived default (0.5x).
    #
    # Fable 5.1 broke the 0.1x cache-read derivation first: it publishes
    # $0.25/MTok against a $10 input rate (0.025x), so deriving the rate
    # billed 4x — on the term that dominates an agent loop, whose prefix is
    # cached by design, and on the number the tenant budget gate aborts
    # against (rate verified 2026-09-22). Fable 5.2 and Mythos 5.2 do the same
    # at $0.20 against $8 (0.025x), Opus 5.5/5.6 at $0.20 against $4 (0.05x).
    "claude-fable-5-2": ModelPrice(8.0, 40.0, cache_read_usd_per_million=0.20),
    "claude-fable-5-1": ModelPrice(10.0, 50.0, cache_read_usd_per_million=0.25),
    "claude-fable-5": ModelPrice(10.0, 50.0),
    "claude-mythos-5-2": ModelPrice(8.0, 40.0, cache_read_usd_per_million=0.20),
    # Mythos 5.1 publishes the same cache-read multiple as Fable 5.1 ($0.25,
    # 0.025x; verified 2026-11-03). The row used the derived 0.1x until then.
    "claude-mythos-5-1": ModelPrice(10.0, 50.0, cache_read_usd_per_million=0.25),
    "claude-mythos-5": ModelPrice(10.0, 50.0),
    "claude-opus-5-6": ModelPrice(4.0, 20.0, cache_read_usd_per_million=0.20),
    "claude-opus-5-5": ModelPrice(4.0, 20.0, cache_read_usd_per_million=0.20),
    "claude-opus-5": ModelPrice(5.0, 25.0),
    "claude-opus-4-8": ModelPrice(5.0, 25.0),
    "claude-opus-4-7": ModelPrice(5.0, 25.0),
    "claude-opus-4-6": ModelPrice(5.0, 25.0),
    # Sonnet 5.5/5.6 keep Sonnet 5's $2 / $10 but publish $0.10 for a cache read
    # (0.05x, half the derived 0.1x). Without a row the id is billed at
    # UNKNOWN_PRICE (100 $/M) and the first call of a Lith turn alone (a ~40k
    # token cache write, 4.95 $) exceeds the 0.50 $ per-run budget.
    "claude-sonnet-5-6": ModelPrice(2.0, 10.0, cache_read_usd_per_million=0.10),
    "claude-sonnet-5-5": ModelPrice(2.0, 10.0, cache_read_usd_per_million=0.10),
    "claude-sonnet-5": ModelPrice(2.0, 10.0),
    "claude-sonnet-4-6": ModelPrice(3.0, 15.0),
    # Haiku 5.5 has two rate cards chosen by prompt length: 0.10 / 0.50 up to
    # 100,000 tokens, 0.50 / 2.50 over it (the whole request, output included).
    # Both cards keep the derived cache rates (0.1x read, 1.25x write), which is
    # what the vendor publishes for each. Pricing it flat would under-charge a
    # long prompt (the silent direction) or over-charge a short one five times.
    "claude-haiku-5-5": ModelPrice(
        0.10,
        0.50,
        long_prompt_threshold_tokens=100_000,
        long_prompt_price=ModelPrice(0.50, 2.50),
    ),
    "claude-haiku-4-5": ModelPrice(1.0, 5.0),
    # OpenAI: every row but gpt-5 was read on 2026-12-22. The cache read is not
    # 0.1x everywhere: gpt-4o and 4o-mini bill half the input rate, gpt-4.1 a
    # quarter (the derived default under-charged them 5x and 2.5x); gpt-6 / 5.x
    # bill 0.05x-0.1x.
    "gpt-6.3-astra": _GPT_6_ASTRA,
    "gpt-6.2-astra": _GPT_6_ASTRA,
    "gpt-6-astra": _openai_card((10.0, 1.00, 50.0), (20.0, 2.00, 75.0)),
    "gpt-6.2-sol": _GPT_6_SOL,
    "gpt-6.1-sol": _GPT_6_SOL,
    "gpt-6-sol": _openai_card((2.0, 0.20, 10.0), (4.0, 0.40, 15.0)),
    "gpt-6.1-terra": _openai_card((1.0, 0.05, 5.0), (2.0, 0.10, 7.5)),
    "gpt-6-luna": _openai_card((0.10, 0.01, 0.50), (0.20, 0.02, 0.75)),
    "gpt-5.6-sol": _GPT_5_5,
    "gpt-5.6-terra": _openai_card((2.0, 0.20, 12.0), (4.0, 0.40, 18.0)),
    "gpt-5.6-luna": _openai_card((0.20, 0.02, 1.20), (0.40, 0.04, 1.80)),
    "gpt-5.5": _GPT_5_5,
    "gpt-5.5-pro": _GPT_PRO,
    "gpt-5.4": _openai_card((2.5, 0.25, 15.0), (5.0, 0.50, 22.5)),
    "gpt-5.4-pro": _GPT_PRO,
    "gpt-5.4-mini": _openai_card((0.75, 0.075, 4.5)),
    "gpt-5.4-nano": _openai_card((0.20, 0.02, 1.25)),
    "gpt-5.2": _openai_card((1.75, 0.175, 14.0)),
    "gpt-5.2-pro": _openai_card((21.0, None, 168.0)),
    "gpt-5.1": _openai_card((1.25, 0.125, 10.0)),
    # gpt-5 is not on the current list: its 2026-05 figure stays, on the dear side.
    "gpt-5": ModelPrice(10.0, 30.0),
    "gpt-4.1": _GPT_4_1,
    "gpt-4.1-mini": _GPT_4_1_MINI,
    "gpt-4o": _GPT_4O,
    "gpt-4o-mini": _GPT_4O_MINI,
    # The four dated ids the page's fine-tuning list names bill at their alias's
    # card. Exact rows, not a suffix rule: snapshots of one family have been
    # priced apart (gpt-4o-2024-05-13 charged twice the input rate); others stay
    # unpriced.
    "gpt-4.1-2025-04-14": _GPT_4_1,
    "gpt-4.1-mini-2025-04-14": _GPT_4_1_MINI,
    "gpt-4o-2024-08-06": _GPT_4O,
    "gpt-4o-mini-2024-07-18": _GPT_4O_MINI,
    # Google: every row was read on 2026-12-20 and again on 2026-12-22 from
    # https://ai.google.dev/gemini-api/docs/pricing; the notes above the
    # shared cards apply to all of them.
    "gemini-4-carbon": _GEMINI_4_CARBON,
    "gemini-4-neon": ModelPrice(3.0, 15.0, cache_read_usd_per_million=0.15),
    "gemini-4-hydrogen": ModelPrice(1.50, 7.50, cache_read_usd_per_million=0.075),
    "gemini-helium": ModelPrice(1.50, 7.50, cache_read_usd_per_million=0.075),
    "gemini-3.8-flash": _GEMINI_FLASH,
    "gemini-3.6-flash": _GEMINI_FLASH,
    "gemini-3.5-flash-lite": _GEMINI_FLASH_LITE_3_5,
    "gemini-3.1-flash-lite": ModelPrice(0.25, 1.50, cache_read_usd_per_million=0.025),
    # The Custom Tools endpoint is billed as 3.1 Pro Preview; it is its own id,
    # and an id with a further suffix never prices from a shorter row.
    "gemini-3.1-pro-preview": _GEMINI_PRO_3_1,
    "gemini-3.1-pro-preview-customtools": _GEMINI_PRO_3_1,
    "gemini-3-flash-preview": ModelPrice(0.50, 3.0, cache_read_usd_per_million=0.05),
    "gemini-2.5-flash-lite": ModelPrice(0.10, 0.40, cache_read_usd_per_million=0.01),
    # Shut down on 2026-12-01 (gemini-4-argon on 2026-12-15). The endpoints
    # still answer, routed to the replacement "at Gemini 3.8 Flash rates", "at
    # Gemini 3.5 Flash-Lite rates" and "at Gemini Carbon rates"
    # (https://ai.google.dev/gemini-api/docs/deprecations), so that is what
    # these ids bill. The 2.5 pair used to carry the 2.5 list prices. Retired
    # ids whose page states no routed rate (gemini-2.0-*, gemini-3.7-flash,
    # gemini-3.5-flash) have no row.
    "gemini-4-argon": _GEMINI_4_CARBON,
    "gemini-2.5-pro": _GEMINI_FLASH,
    "gemini-2.5-flash": _GEMINI_FLASH_LITE_3_5,
    # Local models need no rows: every ``<local-provider>/<model>`` id is
    # priced at zero by ``get_price`` (see LOCAL_PROVIDERS). Listing a few tags
    # here used to imply the opposite — that an unlisted local tag was
    # *unpriced*, which is how a self-hosted model came to be billed at
    # UNKNOWN_PRICE.
}


def normalise_model_id(model: str) -> str:
    """Lowercase *model*; drop Gemini's ``models/`` and any ``claude-`` prefix.

    Bedrock and Vertex expose the same models under decorated ids
    (``us.anthropic.claude-opus-5-v1:0``); matching on the bare family name
    keeps one table valid for every serving backend. Shared by the pricing
    table and the model-capability table
    (:mod:`baselith.core.services.llm.model_capabilities`) so the two can never
    disagree about which model an id names.

    Args:
        model: A model id in any serving backend's spelling.

    Returns:
        str: The lowercased id, starting at ``claude-`` when it contains one.
    """
    text = (model or "").strip().lower().removeprefix("models/")
    index = text.find("claude-")
    return text[index:] if index > 0 else text


#: What may follow a row's id and still name the same model: a release date
#: (``-20251001``, or Vertex's ``@20251001``) and a Bedrock version (``-v1:0``).
#: Nothing else — in particular not ``-5``: ``claude-sonnet-5-7`` is a new
#: model, and pricing it from the ``claude-sonnet-5`` row would hide the
#: missing row the unknown-model policy exists to expose.
_ID_DECORATION_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:[-@]\d{8})?(?:-v\d+(?::\d+)?)?"
)


def _table_row(model_id: str, table: Mapping[str, ModelPrice]) -> ModelPrice | None:
    """The row pricing *model_id*: exact key first, then its decorated forms."""
    price = table.get(model_id)
    if price is not None:
        return price
    normalised = normalise_model_id(model_id)
    best: str | None = None
    for key in table:
        if (
            normalised.startswith(key)
            and _ID_DECORATION_RE.fullmatch(normalised[len(key) :])
            and (best is None or len(key) > len(best))
        ):
            best = key
    return table[best] if best is not None else None


def get_price(
    model_id: str, *, table: Mapping[str, ModelPrice] = DEFAULT_PRICING
) -> ModelPrice:
    """Return the ``ModelPrice`` for ``model_id``.

    Resolution order: an exact table row; then the row of the bare id that a
    decorated one names (vendor prefix stripped as in
    :func:`normalise_model_id`, then a date or Bedrock version suffix allowed
    after the row id); then :data:`LOCAL_PRICE` for a locally-served model;
    then :data:`UNKNOWN_PRICE`. A partner platform's own rate can differ from
    the first-party row: give its decorated id an explicit row in ``table`` —
    an exact key always wins.
    """
    price = _table_row(model_id, table)
    if price is not None:
        return price
    if is_local_model_id(model_id):
        return LOCAL_PRICE
    return UNKNOWN_PRICE


def is_priced(
    model_id: str, *, table: Mapping[str, ModelPrice] = DEFAULT_PRICING
) -> bool:
    """Whether a cost lookup for *model_id* is backed by a real rate.

    True for a table row (resolved as in :func:`get_price`, decorated ids
    included) and for any locally-served model (whose rate is a known zero).
    The unknown-model policy therefore applies only to what is left: a hosted
    model with no row, which is the case worth warning about.
    """
    return _table_row(model_id, table) is not None or is_local_model_id(model_id)


def estimate_cost(
    model_id: str,
    input_tokens: int,
    output_tokens: int,
    *,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    batch: bool = False,
    table: Mapping[str, ModelPrice] = DEFAULT_PRICING,
) -> float:
    """Estimate the USD cost of a single call.

    ``cache_read_tokens``/``cache_write_tokens`` line up with the field
    names on the ``Usage`` dataclass produced by the LLM service layer, so a
    caller can forward ``usage.cache_read_tokens`` / ``usage.cache_write_tokens``
    directly as keyword arguments.
    """
    return get_price(model_id, table=table).estimate(
        input_tokens,
        output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        batch=batch,
    )
