"""An explicit "thinking off" must be off-ish on families that think by default.

On the 5.x Claude families a request with no ``thinking`` param runs adaptive
thinking at the family's default effort, and ``{"type": "disabled"}`` is a
400 on several of them. ``effort="off"`` used to render nothing at all — so
the ``classification`` category (OFF) thought at medium/high, harder than
``summarization`` (LOW). It now renders the minimal legal configuration:
``output_config.effort = "low"`` and no ``thinking`` key. Families where
omitting ``thinking`` means no thinking keep rendering nothing, and a caller
that asks for nothing still gets the provider default.
"""

import pytest

from baselith.core.services.llm.model_capabilities import (
    capabilities_for,
    rejects_forced_tool_choice,
)
from baselith.core.services.llm.providers._anthropic_request import (
    build_request_kwargs,
)
from baselith.core.services.llm.thinking import EffortLevel, resolve_thinking

pytestmark = pytest.mark.unit

THINK_BY_DEFAULT = [
    "claude-opus-5-6",
    "claude-sonnet-5-6",
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5-5",
    "claude-sonnet-5",
    "claude-haiku-5-5",
    "claude-fable-5-2",
    "claude-fable-5-1",
    "claude-fable-5",
    "claude-mythos-5-2",
    "claude-mythos-5-1",
    "claude-mythos-5",
    # Decorated spellings resolve to the same rows.
    "us.anthropic.claude-opus-5-5-v1:0",
    # An unlisted 5.x id is assumed to follow its generation.
    "claude-opus-6",
]

OMISSION_MEANS_OFF = [
    "claude-opus-4-8",
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "claude-haiku-4-5",
    "claude-3-5-sonnet-20240620",
    # An unlisted 4.7+ id stays on the conservative side.
    "claude-opus-4-9",
]


class TestCapabilityFlag:
    @pytest.mark.parametrize("model", THINK_BY_DEFAULT)
    def test_5x_families_think_by_default(self, model):
        assert capabilities_for(model).thinking_on_by_default is True

    @pytest.mark.parametrize("model", OMISSION_MEANS_OFF)
    def test_older_families_do_not(self, model):
        assert capabilities_for(model).thinking_on_by_default is False


class TestExplicitOff:
    @pytest.mark.parametrize("model", THINK_BY_DEFAULT)
    def test_off_renders_the_lowest_tier_and_no_thinking_key(self, model):
        kwargs = resolve_thinking(effort="off", max_tokens=2048).to_kwargs(model)

        assert kwargs == {"max_tokens": 2048, "output_config": {"effort": "low"}}

    @pytest.mark.parametrize("model", OMISSION_MEANS_OFF)
    def test_off_renders_nothing_where_omission_already_means_off(self, model):
        kwargs = resolve_thinking(effort="off", max_tokens=2048).to_kwargs(model)

        assert "thinking" not in kwargs
        assert "output_config" not in kwargs

    def test_off_is_recorded_on_the_plan(self):
        plan = resolve_thinking(effort=EffortLevel.OFF)

        assert plan.enabled is False
        assert plan.effort is EffortLevel.OFF

    def test_off_never_sends_disabled_or_between_tools(self):
        # Both are 400s (or constrained) on Sonnet 5.5; the effort floor is not.
        kwargs = build_request_kwargs("claude-sonnet-5-5", {"effort": "off"})

        assert "thinking" not in kwargs
        assert kwargs["output_config"] == {"effort": "low"}

    def test_off_is_cheaper_than_low_on_a_5x_family(self):
        off = build_request_kwargs("claude-opus-5", {"effort": "off"})
        low = build_request_kwargs("claude-opus-5", {"effort": "low"})

        assert off["output_config"] == {"effort": "low"}
        assert "thinking" not in off
        assert low["thinking"] == {"type": "adaptive"}


class TestUnsetKeepsTheProviderDefault:
    @pytest.mark.parametrize("model", THINK_BY_DEFAULT + OMISSION_MEANS_OFF)
    def test_no_effort_sends_no_thinking_config(self, model):
        kwargs = build_request_kwargs(model, {})

        assert "thinking" not in kwargs
        assert "output_config" not in kwargs

    def test_no_request_leaves_the_plan_effort_unset(self):
        assert resolve_thinking().effort is None


class TestNewRows:
    @pytest.mark.parametrize(
        "model",
        [
            "claude-opus-5-6",
            "claude-sonnet-5-6",
            "claude-opus-5-5",
            "claude-fable-5-2",
            "claude-mythos-5-2",
        ],
    )
    def test_the_current_rows_reject_a_forced_tool_choice(self, model):
        assert rejects_forced_tool_choice(model) is True

    @pytest.mark.parametrize("model", ["claude-opus-5", "claude-fable-5"])
    def test_their_shorter_prefixes_still_accept_one(self, model):
        assert rejects_forced_tool_choice(model) is False

    def test_a_bedrock_spelling_resolves_to_the_new_row(self):
        assert rejects_forced_tool_choice("anthropic.claude-fable-5-2-v1:0") is True
