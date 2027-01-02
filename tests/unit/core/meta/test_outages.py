"""An outage is never one of the perspectives, nor a round of the debate."""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.meta.debate import InternalDebate
from baselith.core.meta.ensemble import PersonaEnsemble
from baselith.core.meta.types import DebateRole, Perspective
from baselith.core.personas import Persona
from baselith.core.services.llm.exceptions import LLMProviderError

pytestmark = pytest.mark.unit


class _Model:
    """Fails on every prompt that holds one of ``broken``."""

    def __init__(self, *broken: str) -> None:
        self._broken = broken

    async def generate_response(self, prompt: str, **_: Any) -> str:
        if any(word in prompt for word in self._broken):
            raise LLMProviderError("503")
        return "AGREEMENTS:\n- costs\n- time\nDISAGREEMENTS:\n- None"


def _ensemble(model: _Model) -> PersonaEnsemble:
    ensemble = PersonaEnsemble(
        personas=[Persona(name=name, description=name) for name in ("ada", "bo")]
    )
    ensemble._llm_service = model  # type: ignore[assignment]
    return ensemble


async def test_a_persona_that_could_not_answer_is_left_out() -> None:
    answers = await _ensemble(_Model("ada")).generate_perspectives("q")
    assert [p.persona_name for p in answers] == ["bo"]


async def test_no_answer_at_all_is_a_failure() -> None:
    with pytest.raises(LLMProviderError):
        await _ensemble(_Model("ada", "bo")).generate_perspectives("q")


def _debate(model: _Model) -> InternalDebate:
    debate = InternalDebate(max_rounds=1)
    debate._llm_service = model  # type: ignore[assignment]
    return debate


_SIDES = [
    Perspective("ada", DebateRole.ADVOCATE, "costs are fine"),
    Perspective("bo", DebateRole.CRITIC, "costs are not"),
]


async def test_a_debate_survives_one_failed_call() -> None:
    result = await _debate(_Model("critically respond")).run(_SIDES, "q")
    assert result.rounds[0].counterarguments == []
    assert result.rounds[0].agreements == ["costs", "time"]


async def test_a_debate_where_nobody_answered_has_no_verdict() -> None:
    with pytest.raises(LLMProviderError):
        await _debate(_Model("q")).run(_SIDES, "q")
