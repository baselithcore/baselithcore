"""The exact prompt the group-chat moderator sends today, pinned.

The moderator reads the transcript tail and names the next speaker. The text of
that prompt is observable behaviour of a stable package; this test states it
literally, so a change that alters it has to say so.
"""

from __future__ import annotations

import pytest

from baselith.core.agent.group_chat import ChatMessage, LLMManagerSelector

pytestmark = [pytest.mark.unit]


class _Participant:
    def __init__(self, name: str, capabilities: list[str]) -> None:
        self.name = name
        self.capabilities = capabilities


class _LLM:
    def __init__(self, answer: str = '{"reasoning": "r", "speaker": "b"}') -> None:
        self.prompts: list[str] = []
        self._answer = answer

    async def generate_response(self, prompt: str, json: bool = False) -> str:
        self.prompts.append(prompt)
        return self._answer


async def test_the_moderator_prompt_is_pinned():
    llm = _LLM()
    selector = LLMManagerSelector(llm, transcript_tail=2)
    roster = [_Participant("a", ["x", "y"]), _Participant("b", [])]

    chosen = await selector.select(
        roster,
        "the topic",
        [ChatMessage("a", "one"), ChatMessage("b", "two"), ChatMessage("a", "three")],
    )

    assert chosen.name == "b"
    assert llm.prompts == [
        "You are moderating a working conversation. Pick who should speak next."
        "\n\nTOPIC: the topic\n\nPARTICIPANTS:\n- a: x, y\n- b: generalist"
        "\n\nTRANSCRIPT (most recent last):\nb: two\na: three"
        "\n\nWrite your reasoning FIRST, then answer with JSON in this exact key "
        "order:\n{\n"
        '    "reasoning": "<why this participant moves the conversation forward>",\n'
        '    "speaker": "<exact participant name>"\n}'
    ]


async def test_an_empty_transcript_reads_not_started():
    llm = _LLM()

    await LLMManagerSelector(llm).select([_Participant("a", [])], "t", [])

    assert "TRANSCRIPT (most recent last):\n(not started)" in llm.prompts[0]


async def test_a_non_string_message_still_renders_as_it_always_did():
    llm = _LLM()

    await LLMManagerSelector(llm).select(
        [_Participant("a", [])],
        "t",
        [ChatMessage("a", None)],  # type: ignore[arg-type]
    )

    assert "TRANSCRIPT (most recent last):\na: None\n" in llm.prompts[0]
