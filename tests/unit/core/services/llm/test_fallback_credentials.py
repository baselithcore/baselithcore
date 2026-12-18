"""A fallback stage on the deployment's provider keeps the deployment's key.

On production the default provider's key arrives as ``LLM_OPENAI_API_KEY`` (an
alias of the primary ``api_key``). A plugin pinned to Anthropic gets a config
clone whose primary key is the Anthropic one, and the ``openai:...`` fallback
stage built from that clone failed with "OpenAI API key is required" — so an
Anthropic outage took the pinned plugin down entirely.
"""

from unittest.mock import AsyncMock, patch

from pydantic import SecretStr

from baselith.core.config.services import LLMConfig
from baselith.core.services.llm import _fallback_support
from baselith.core.services.llm.service import LLMService


def _config(**fields):
    with patch.dict("os.environ", {}, clear=True):
        return LLMConfig(enable_cache=False, **fields)


def _service(config):
    with patch.object(LLMService, "_create_provider", return_value=AsyncMock()):
        return LLMService(config=config, enable_cache=False)


def _clone(base, provider, model):
    _fallback_support._fallback_services.clear()
    try:
        with patch.object(LLMService, "_create_provider", return_value=AsyncMock()):
            return _fallback_support._clone_service(base, provider, model)
    finally:
        _fallback_support._fallback_services.clear()


CENTRAL = dict(
    provider="openai",
    model="gpt-6-luna",
    api_key=SecretStr("sk-openai"),
    api_base="https://gateway.example/v1",
    fallback_chain="openai:gpt-6-luna",
)


def _pinned():
    """The clone a per-plugin pin builds: provider, model, key and base replaced."""
    central = _config(**CENTRAL)
    return central, central.model_copy(
        update={
            "provider": "anthropic",
            "model": "claude-sonnet-5-5",
            "api_key": SecretStr("sk-ant-pinned"),
            "api_base": None,
        }
    )


def test_a_pinned_base_falls_back_with_the_central_key_and_endpoint():
    central, pinned = _pinned()
    with patch("baselith.core.config.get_llm_config", return_value=central):
        clone = _clone(_service(pinned), "openai", "gpt-6-luna")
    assert clone.config.api_key.get_secret_value() == "sk-openai"
    assert clone.config.api_base == "https://gateway.example/v1"
    assert clone.config.fallback_chain == ""


def test_the_pinned_key_never_leaks_into_another_provider():
    central, pinned = _pinned()
    with patch("baselith.core.config.get_llm_config", return_value=central):
        clone = _clone(_service(pinned), "openai", "gpt-6-luna")
    assert clone.config.api_key.get_secret_value() != "sk-ant-pinned"


def test_a_dedicated_key_on_the_base_still_wins():
    central, pinned = _pinned()
    pinned = pinned.model_copy(update={"openai_api_key": SecretStr("sk-dedicated")})
    with patch("baselith.core.config.get_llm_config", return_value=central):
        clone = _clone(_service(pinned), "openai", "gpt-6-luna")
    assert clone.config.api_key.get_secret_value() == "sk-dedicated"


def test_an_unpinned_base_is_unchanged():
    central = _config(**CENTRAL)
    base = _service(central.model_copy(update={"fallback_chain": "openai:gpt-mini"}))
    with patch("baselith.core.config.get_llm_config", return_value=central):
        clone = _clone(base, "openai", "gpt-mini")
    assert clone.config.api_key.get_secret_value() == "sk-openai"


def test_a_stage_on_a_provider_nobody_configured_still_has_no_key():
    central, pinned = _pinned()
    with patch("baselith.core.config.get_llm_config", return_value=central):
        clone = _clone(_service(pinned), "gemini", "gemini-x")
    assert clone.config.api_key is None


def test_a_base_with_a_chain_of_its_own_never_borrows_the_central_key():
    central, pinned = _pinned()
    own = pinned.model_copy(update={"fallback_chain": "openai:gpt-other"})
    with patch("baselith.core.config.get_llm_config", return_value=central):
        clone = _clone(_service(own), "openai", "gpt-other")
    assert clone.config.api_key is None


# -- a stage is cached by where it dials, and the egress check reads the same place ----------


def _two_bases():
    """Two bases that resolve ``openai:gpt-6-luna`` to different servers.

    The central one has a gateway of the deployment's own; the pinned one (a plugin on
    Ollama with a key of its own for OpenAI) has no endpoint for it, so its stage dials the
    vendor's host.
    """
    central = _config(
        **{
            **CENTRAL,
            "api_base": "http://gateway.corp.local/v1",
            "ollama_api_base": None,
        }
    )
    pinned = central.model_copy(
        update={
            "provider": "ollama",
            "model": "qwen",
            "api_base": None,
            "openai_api_key": SecretStr("sk-dedicated"),
        }
    )
    return central, pinned


def test_two_bases_never_share_a_stage_that_dials_different_servers():
    central, pinned = _two_bases()
    _fallback_support._fallback_services.clear()
    try:
        with (
            patch("baselith.core.config.get_llm_config", return_value=central),
            patch.object(LLMService, "_create_provider", return_value=AsyncMock()),
        ):
            first = _fallback_support._clone_service(
                _service(central), "openai", "gpt-6-luna"
            )
            second = _fallback_support._clone_service(
                _service(pinned), "openai", "gpt-6-luna"
            )
            again = _fallback_support._clone_service(
                _service(central), "openai", "gpt-6-luna"
            )
    finally:
        _fallback_support._fallback_services.clear()
    assert first.config.api_base == "http://gateway.corp.local/v1"
    assert second.config.api_base is None
    assert second is not first
    assert again is first  # the same base still finds its own stage


def test_the_egress_check_reads_the_endpoint_the_stage_dials():
    from baselith.core.compliance.egress import model_hops

    central, pinned = _two_bases()
    with patch("baselith.core.config.get_llm_config", return_value=central):
        on_gateway = model_hops(_service(central), ("openai",))[-1]
        on_vendor = model_hops(_service(pinned), ("ollama", "openai"))[-1]
        dialed = {
            "central": _clone(
                _service(central), "openai", "gpt-6-luna"
            ).config.api_base,
            "pinned": _clone(_service(pinned), "openai", "gpt-6-luna").config.api_base,
        }
    assert (on_gateway.host, on_gateway.local) == ("gateway.corp.local", True)
    assert (on_vendor.host, on_vendor.local) == (None, False)
    assert dialed == {"central": "http://gateway.corp.local/v1", "pinned": None}
