"""One model call of the text-parsed ReAct loop.

That loop keeps its conversation as ``{"role", "content"}`` entries and sends it
as a single prompt. Here it is bounded, flattened and sent; and when the provider
says it is too long, it is read as the messages the other loops hold, so the one
way of shortening a conversation
(:mod:`baselith.core.reasoning.overflow_recovery`) serves this loop too.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from baselith.core.orchestration.run_inbox import is_framed
from baselith.core.reasoning.history import compact_messages
from baselith.core.reasoning.overflow_recovery import HistoryCuts, send_fitting

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.services.llm.messages import Message

__all__ = ["send_text_turn"]


def _as_messages(entries: list[dict[str, str]]) -> list[Message]:
    """The entries, each observation as the tool result it is.

    The first entry of the user is the task, and one sent while the run was
    working is framed. The loop writes every other one: an observation.
    """
    from baselith.core.services.llm.messages import Message, TextBlock, ToolResultBlock

    messages: list[Message] = []
    for index, entry in enumerate(entries):
        text = entry["content"]
        if entry["role"] == "assistant":
            messages.append(Message(role="assistant", content=[TextBlock(text=text)]))
        elif index == 0 or is_framed(text):
            messages.append(Message.user(text))
        else:
            messages.append(
                Message.tool_results([ToolResultBlock(tool_use_id="", content=text)])
            )
    return messages


def _as_entries(messages: list[Message]) -> list[dict[str, str]]:
    return [
        {
            "role": message.role,
            "content": "".join(
                str(getattr(block, "text", "") or getattr(block, "content", ""))
                for block in message.content
            ),
        }
        for message in messages
    ]


def _prompt(messages: list[Message]) -> str:
    return "\n\n".join(
        f"{entry['role'].capitalize()}: {entry['content']}"
        for entry in _as_entries(messages)
    )


async def send_text_turn(
    llm: Any, messages: list[dict[str, str]], cuts: HistoryCuts
) -> str:
    """The model's answer to ``messages``.

    When the provider said they were too long, ``messages`` is replaced in place
    by what was answered: the turns after it would only be refused again.

    Args:
        llm: The loop's LLM service.
        messages: The conversation, system prompt first.
        cuts: Counts what was left out.

    Raises:
        LLMContextOverflowError: It is too long and nothing is left to cut.
    """
    bounded = compact_messages(messages)
    system = [entry for entry in bounded if entry["role"] == "system"]

    async def _send(turns: list[Message]) -> str:
        # Reached through an untyped lazy accessor: bound before it is returned.
        answer: str = await llm.generate_response(
            prompt=_prompt(turns),
            system_prompt=system[0]["content"] if system else None,
        )
        return answer

    sent = await send_fitting(
        _send, _as_messages([e for e in bounded if e["role"] != "system"])
    )
    if sent.shortened:
        messages[:] = [*system, *_as_entries(sent.history)]
        cuts.add(sent.shortened, sent.user_text_cut)
    return sent.result
