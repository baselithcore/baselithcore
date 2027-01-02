"""A strict per-plugin pin is served as written or the call is refused.

A normal pin is a preference: unusable, it falls back to the deployment default.
A strict one says where a plugin's data may go, so nothing may send the call to
another provider: not an unusable target, and not the fallback chain.
"""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from baselith.core.config.services import LLMConfig
from baselith.core.context import reset_plugin_context, set_plugin_context
from baselith.core.services.llm import governed, runtime
from baselith.core.services.llm.exceptions import PinnedProviderUnavailableError
from baselith.core.services.llm.policy import (
    PluginLLMPolicy,
    policy_as_meta,
    policy_from_meta,
    set_plugin_llm_policy_resolver,
)
from baselith.core.services.llm.runtime import get_llm_service, reset_llm_service

UNUSABLE = [
    pytest.param(PluginLLMPolicy("anthropic", "claude-x", strict=True), id="no-key"),
    pytest.param(PluginLLMPolicy("anthropic", strict=True), id="no-model"),
    pytest.param(PluginLLMPolicy("skynet", "t-800", strict=True), id="unsupported"),
]


@pytest.fixture(autouse=True)
def deployment(monkeypatch: pytest.MonkeyPatch):
    """Ollama by default, no hosted key, a fallback chain, plugin ``p1`` bound."""
    with patch.dict(os.environ, {}, clear=True):
        config = LLMConfig(
            _env_file=None,
            provider="ollama",
            model="base-model",
            fallback_chain="openai:gpt-4o",
        )
    monkeypatch.setattr(runtime, "get_llm_config", lambda: config)
    monkeypatch.setattr(governed, "get_llm_config", lambda: config)
    reset_llm_service()
    token = set_plugin_context("p1")
    yield
    reset_plugin_context(token)
    set_plugin_llm_policy_resolver(None)
    reset_llm_service()


def _pin(policy: PluginLLMPolicy) -> None:
    set_plugin_llm_policy_resolver(lambda _name, _scope=None: policy)


@pytest.mark.parametrize("policy", UNUSABLE)
def test_an_unusable_strict_pin_is_refused(policy: PluginLLMPolicy) -> None:
    _pin(policy)
    with pytest.raises(PinnedProviderUnavailableError, match=str(policy.provider)):
        get_llm_service()


@pytest.mark.parametrize("policy", UNUSABLE)
def test_the_same_pin_without_strict_still_falls_back(policy: PluginLLMPolicy) -> None:
    _pin(PluginLLMPolicy(policy.provider, policy.model))
    assert get_llm_service().config.provider == "ollama"


def test_a_strict_pin_never_fails_over_to_another_provider() -> None:
    _pin(PluginLLMPolicy("ollama", "local-model"))
    assert get_llm_service().config.fallback_chain == "openai:gpt-4o"

    _pin(PluginLLMPolicy("ollama", "local-model", strict=True))
    pinned = get_llm_service()
    assert pinned._resolve_model("other") == "local-model"
    assert pinned.config.fallback_chain == ""


async def test_a_service_taken_before_the_pin_refuses_the_call_too() -> None:
    held = get_llm_service()
    _pin(PluginLLMPolicy("anthropic", "claude-x", strict=True))
    with pytest.raises(PinnedProviderUnavailableError):
        await held.generate_response("hello")


@pytest.mark.parametrize("policy", UNUSABLE)
def test_a_queued_job_carries_the_strictness(policy: PluginLLMPolicy) -> None:
    assert policy_from_meta(policy_as_meta(policy)) == policy
    lenient = PluginLLMPolicy("ollama", "m")
    assert "strict" not in (policy_as_meta(lenient) or {})
    assert policy_from_meta(policy_as_meta(lenient)) == lenient


class TestPluginsWithTheirOwnClient:
    @pytest.mark.parametrize("policy", UNUSABLE[1:])
    def test_an_unusable_strict_pin_is_refused(self, policy: PluginLLMPolicy) -> None:
        _pin(policy)
        with pytest.raises(PinnedProviderUnavailableError):
            governed.resolve_governed_client_config("p1")

    def test_a_failed_resolution_is_refused_only_when_strict(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*_args: object) -> None:
            raise RuntimeError("credential store down")

        monkeypatch.setattr(governed, "api_key_for", boom)
        _pin(PluginLLMPolicy("ollama", "m"))
        assert governed.resolve_governed_client_config("p1") is None
        _pin(PluginLLMPolicy("ollama", "m", strict=True))
        with pytest.raises(PinnedProviderUnavailableError):
            governed.resolve_governed_client_config("p1")

    def test_the_client_is_told_the_pin_is_strict(self) -> None:
        _pin(PluginLLMPolicy("ollama", "m", strict=True))
        config = governed.resolve_governed_client_config("p1")
        assert config is not None and config.strict is True

    def test_voice_refuses_a_strict_pin_it_cannot_speak_to(self) -> None:
        from baselith.core.services.voice.errors import VoiceNotConfiguredError
        from baselith.core.services.voice.service import VoiceService

        voice = VoiceService(plugin="p1")
        _pin(PluginLLMPolicy("gemini", "g"))
        assert voice._governed() is None
        _pin(PluginLLMPolicy("gemini", "g", strict=True))
        with pytest.raises(VoiceNotConfiguredError, match="strict"):
            voice._governed()


# -- the resolver itself fails ------------------------------------------------------


def _resolver_answering(*answers: PluginLLMPolicy | None) -> None:
    """A policy source that gives ``answers`` in turn, then is down for good."""
    left = list(answers)

    def resolve(_name: str, _scope: str | None = None) -> PluginLLMPolicy | None:
        if not left:
            raise RuntimeError("policy store down")
        return left.pop(0)

    set_plugin_llm_policy_resolver(resolve)


STRICT = PluginLLMPolicy("ollama", "local-model", strict=True)
LOOSE = PluginLLMPolicy("ollama", "local-model")


def test_a_plugin_last_known_to_be_strict_is_refused(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _resolver_answering(STRICT)
    assert get_llm_service()._resolve_model("other") == "local-model"

    with caplog.at_level("ERROR"), pytest.raises(PinnedProviderUnavailableError):
        get_llm_service()
    assert "llm_policy_resolver_failed" in caplog.text
    with pytest.raises(PinnedProviderUnavailableError):
        governed.resolve_governed_client_config("p1")


@pytest.mark.parametrize(
    "answers",
    [(), (None,), (LOOSE,), (STRICT, LOOSE), (STRICT, None)],
    ids=["never-answered", "no-pin", "preference", "relaxed", "unpinned"],
)
def test_any_other_plugin_keeps_working(
    answers: tuple[PluginLLMPolicy | None, ...], caplog: pytest.LogCaptureFixture
) -> None:
    _resolver_answering(*answers)
    for _ in answers:
        get_llm_service()
    with caplog.at_level("ERROR"):
        assert get_llm_service()._resolve_model("other") == "other"
    assert "llm_policy_resolver_failed" in caplog.text


def test_one_plugins_strict_pin_does_not_stop_another() -> None:
    _resolver_answering(STRICT)
    get_llm_service()
    token = set_plugin_context("p2")
    try:
        assert get_llm_service()._resolve_model("other") == "other"
    finally:
        reset_plugin_context(token)


def test_a_job_queued_meanwhile_carries_the_last_strict_pin() -> None:
    from baselith.core.task_queue.scheduler import ambient_job_meta

    _resolver_answering(STRICT)
    get_llm_service()
    assert policy_from_meta(ambient_job_meta()["llm_policy"]) == STRICT
