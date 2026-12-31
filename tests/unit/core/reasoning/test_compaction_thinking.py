"""Compaction versus signed thinking blocks.

A thinking block's signature binds every message before it. Rewriting an
older turn while a later turn keeps its thinking block invalidates that block,
and the newest model families reject the whole request. The only edits that
stay valid are removing a leading run, a trailing run, or all thinking blocks.
So whenever :func:`compact_message_history` changes a message, every thinking
block from that message onward is dropped (a trailing run), and the history is
left exactly as it was when nothing changes.
"""

from __future__ import annotations

from baselith.core.reasoning.history import (
    compact_message_history,
    strip_thinking,
)
from baselith.core.services.llm.messages import (
    Message,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
)

LONG = "observation " * 200
SIG = {"type": "thinking", "thinking": "plan", "signature": "sig"}
REDACTED = {"type": "redacted_thinking", "data": "opaque"}


def _thinking_turn(call_id: str) -> Message:
    return Message(
        role="assistant",
        content=[
            ThinkingBlock(payload=dict(SIG)),
            TextBlock("next step"),
            ToolUseBlock(id=call_id, name="lookup", input={"q": "x"}),
        ],
    )


def _has_thinking(message: Message) -> bool:
    return any(isinstance(b, ThinkingBlock) for b in message.content)


def _history() -> list[Message]:
    return [
        Message.user("task"),
        Message(
            role="assistant",
            content=[ToolUseBlock(id="t1", name="lookup", input={"q": "a"})],
        ),
        Message.tool_results([ToolResultBlock(tool_use_id="t1", content=LONG)]),
        _thinking_turn("t2"),
        Message.tool_results([ToolResultBlock(tool_use_id="t2", content="ok")]),
    ]


class TestCompactionStripsLaterThinking:
    def test_an_edited_early_turn_strips_every_later_thinking_block(self) -> None:
        history = _history()

        out = compact_message_history(history, max_tokens=50, keep_recent=2)

        assert out[2].content[0].content.startswith("[compacted]")
        assert not any(_has_thinking(m) for m in out[2:])
        # Text and the tool call of the stripped turn are kept, in order.
        assert [type(b) for b in out[3].content] == [TextBlock, ToolUseBlock]
        assert out[3].content[1].id == "t2"

    def test_thinking_before_the_first_edit_is_kept(self) -> None:
        """A leading run of thinking blocks stays valid, so it is not touched."""
        history = [
            Message.user("task"),
            _thinking_turn("t0"),
            Message.tool_results([ToolResultBlock(tool_use_id="t0", content=LONG)]),
            _thinking_turn("t1"),
            Message.tool_results([ToolResultBlock(tool_use_id="t1", content="ok")]),
        ]

        out = compact_message_history(history, max_tokens=50, keep_recent=2)

        assert out[1] is history[1]
        assert _has_thinking(out[1])
        assert out[2].content[0].content.startswith("[compacted]")
        assert not _has_thinking(out[3])

    def test_no_edit_leaves_the_history_identical(self) -> None:
        history = _history()

        out = compact_message_history(history, max_tokens=100_000, keep_recent=2)

        assert all(a is b for a, b in zip(out, history, strict=True))
        assert _has_thinking(out[3])

    def test_over_budget_but_nothing_compactable_leaves_thinking(self) -> None:
        """Over budget with every candidate protected: no edit, no stripping."""
        history = [Message.user(LONG), _thinking_turn("t1"), Message.user("go")]

        out = compact_message_history(history, max_tokens=10, keep_recent=2)

        assert all(a is b for a, b in zip(out, history, strict=True))

    def test_pairings_survive_and_the_input_is_not_mutated(self) -> None:
        history = _history()

        out = compact_message_history(history, max_tokens=50, keep_recent=2)

        uses = [b.id for m in out for b in m.content if isinstance(b, ToolUseBlock)]
        results = [
            b.tool_use_id
            for m in out
            for b in m.content
            if isinstance(b, ToolResultBlock)
        ]
        assert uses == results == ["t1", "t2"]
        assert _has_thinking(history[3]), "input history was mutated"


class TestStripThinking:
    def test_redacted_thinking_is_stripped_too(self) -> None:
        message = Message(
            role="assistant",
            content=[ThinkingBlock(payload=dict(REDACTED)), TextBlock("answer")],
        )

        out = strip_thinking([message])

        assert [type(b) for b in out[0].content] == [TextBlock]

    def test_a_thinking_only_turn_never_becomes_empty(self) -> None:
        message = Message(role="assistant", content=[ThinkingBlock(payload=dict(SIG))])

        out = strip_thinking([Message.user("task"), message])

        assert len(out[1].content) == 1
        assert isinstance(out[1].content[0], TextBlock)
        assert out[1].content[0].text

    def test_messages_before_start_and_without_thinking_are_shared(self) -> None:
        history = [_thinking_turn("t0"), Message.user("x"), _thinking_turn("t1")]

        out = strip_thinking(history, start=1)

        assert out[0] is history[0]
        assert out[1] is history[1]
        assert not _has_thinking(out[2])
        assert _has_thinking(history[2])
