"""The default vision models are models that are still served and are priced.

``gemini-2.0-flash`` stayed the Google default after Google shut it down, and it
has no price row, so a deployment that never set ``VISION_GOOGLE_MODEL`` was
costed at ``UNKNOWN_PRICE``. The built-in fallbacks in ``VisionService`` also
held a retired Anthropic id. These tests hold the defaults to two rules: a
hosted default has a price row, and the fallback equals the configured default.
"""

import pytest

from baselith.core.config.multimodal import VisionConfig
from baselith.core.models.pricing import is_priced
from baselith.core.services.vision.service import VisionProvider, VisionService

_FIELDS = {
    VisionProvider.ANTHROPIC: "anthropic_model",
    VisionProvider.GOOGLE: "google_model",
}


@pytest.mark.parametrize("provider", list(_FIELDS))
def test_the_configured_default_has_a_price_row(provider: VisionProvider) -> None:
    default = VisionConfig.model_fields[_FIELDS[provider]].default

    assert is_priced(default), f"{default} has no price row"


@pytest.mark.parametrize("provider", list(_FIELDS))
def test_the_service_fallback_is_the_configured_default(
    provider: VisionProvider,
) -> None:
    default = VisionConfig.model_fields[_FIELDS[provider]].default

    assert VisionService.DEFAULT_MODELS[provider] == default


def test_the_google_default_is_not_a_shut_down_model() -> None:
    default = VisionConfig.model_fields["google_model"].default

    assert not default.startswith("gemini-2.0")
