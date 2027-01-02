"""A question over documents, made smaller when it does not fit the model.

A provider that refuses a request as too long used to end the answer in an error.
The retrieval handlers send a shorter one instead, by the rule every agent loop
follows (:mod:`baselith.core.reasoning.overflow_recovery`). What goes first is what
matters least to the answer:

1. the documents that ranked lowest; the best one always stays;
2. the assistant's own earlier answers, to an excerpt;
3. the middle of that best document;
4. the middle of what the user wrote earlier, marked where it was cut.

The question, and what the user stated about themselves, are never cut. The model
is told what is missing, and the caller can read it on the request that was
answered.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.handlers.rag_prompt import render_rag_document
from baselith.core.orchestration.tool_output import cut_enveloped
from baselith.core.reasoning.history import compact_message_history
from baselith.core.reasoning.overflow_recovery import MIN_SAVING, shorten_history
from baselith.core.utils.tokens import estimate_tokens

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.services.llm.messages import Message
    from baselith.core.services.llm.prompt_parts import SegmentedPrompt

logger = get_logger(__name__)

__all__ = ["RagRequest"]

#: Where a turn of the formatted history starts (``ChatHistoryManager.load``). One
#: quoted inside an answer only changes which text is shortened first.
_SPEAKER = re.compile(r"(?:\A|\n+)(User|Assistant): ")

#: Shortest the best document is cut to, in characters of its rendered form.
_MIN_DOCUMENT_CHARS: Final = 800

_DOCUMENT_CUT: Final = "\n… [truncated to fit the model] …\n"


def _turns(history: str) -> list[Message]:
    """The formatted history as messages; text before the first label is the user's."""
    from baselith.core.services.llm.messages import Message

    lead, *rest = _SPEAKER.split(history.strip())
    turns = [Message.user(lead)] if lead else []
    for speaker, text in zip(rest[::2], rest[1::2], strict=True):
        turns.append(
            Message.user(text) if speaker == "User" else Message.assistant(text)
        )
    return turns


def _formatted(turns: list[Message]) -> str:
    """The messages back in the form the history came in."""
    text = ""
    for turn in turns:
        gap = "\n" if turn.role == "assistant" else "\n\n"
        text += f"{gap if text else ''}{turn.role.capitalize()}: {turn.text}"
    return text


@dataclass(frozen=True)
class RagRequest:
    """What the model is asked, in the parts it can be shortened by.

    Attributes:
        results: The retrieved chunks the model reads, best first.
        context_text: The same, rendered.
        query: The user's question.
        history: Earlier turns, formatted.
        user_memories: What the user stated about themselves, enveloped.
        documents_left_out: How many retrieved chunks were dropped.
        conversation_cut: Whether earlier turns were shortened.
    """

    results: list[Any]
    context_text: str
    query: str
    history: str = ""
    user_memories: str = ""
    documents_left_out: int = 0
    conversation_cut: bool = False

    async def prompt(self) -> SegmentedPrompt:
        """The user prompt for the model."""
        from baselith.core.orchestration.handlers.rag import build_rag_user_prompt_async

        return await build_rag_user_prompt_async(
            self.context_text + self._note(),
            self.query,
            self.history,
            self.user_memories,
        )

    def cuts(self) -> dict[str, Any]:
        """What was left out, for the answer's metadata; empty when nothing was."""
        if not (self.documents_left_out or self.conversation_cut or self._is_cut()):
            return {}
        return {
            "shortened_to_fit": {
                "documents_left_out": self.documents_left_out,
                "document_cut": self._is_cut(),
                "conversation_cut": self.conversation_cut,
            }
        }

    def shorter(self) -> RagRequest | None:
        """This request at about half its size, or ``None`` when it cannot be."""
        size = self._size()
        current = self
        for step in (
            RagRequest._fewer_documents,
            RagRequest._shorter_answers,
            RagRequest._shorter_document,
            RagRequest._shorter_conversation,
        ):
            current = step(current, size // 2)
            if current._size() <= size * (1 - MIN_SAVING):
                logger.warning(
                    "rag_request_shortened est_tokens=%d was=%d documents_left_out=%d "
                    "conversation_cut=%s",
                    current._size(),
                    size,
                    current.documents_left_out,
                    current.conversation_cut,
                )
                return current
        return None

    def _size(self) -> int:
        return estimate_tokens(self.context_text) + estimate_tokens(self.history)

    def _is_cut(self) -> bool:
        return _DOCUMENT_CUT in self.context_text

    def _note(self) -> str:
        """What the model is told is missing. The runtime's words, in no envelope."""
        missing = []
        if self.documents_left_out:
            missing.append(f"{self.documents_left_out} less relevant documents")
        if self.conversation_cut:
            missing.append("parts of the conversation so far")
        if not missing:
            return ""
        return (
            f"\n\n[Left out because the request was too long: {' and '.join(missing)}. "
            "If the answer may depend on them, say that it is based on part of the "
            "material.]"
        )

    def _fewer_documents(self, target: int) -> RagRequest:
        room = target - estimate_tokens(self.history)
        kept: list[str] = []
        for result in self.results:
            rendered = render_rag_document(result.document.id, result.document.content)
            room -= estimate_tokens(rendered)
            if kept and room < 0:
                break
            kept.append(rendered)
        dropped = len(self.results) - len(kept)
        if not dropped:
            return self
        return replace(
            self,
            results=self.results[: len(kept)],
            context_text="\n\n".join(kept),
            documents_left_out=self.documents_left_out + dropped,
        )

    def _shorter_answers(self, target: int) -> RagRequest:
        room = max(target - estimate_tokens(self.context_text), 1)
        turns = _turns(self.history)
        return self._with_turns(
            turns,
            compact_message_history(
                turns, max_tokens=room, keep_recent=0, protect_head=0
            ),
        )

    def _shorter_document(self, target: int) -> RagRequest:
        size = estimate_tokens(self.context_text)
        room = max(target - estimate_tokens(self.history), 0)
        chars = max(
            int(len(self.context_text) * room / max(size, 1)), _MIN_DOCUMENT_CHARS
        )
        cut = cut_enveloped(
            self.context_text,
            head=chars - chars // 3,
            tail=chars // 3,
            marker=_DOCUMENT_CUT,
        )
        return replace(self, context_text=cut)

    def _shorter_conversation(self, target: int) -> RagRequest:
        turns = _turns(self.history)
        return self._with_turns(
            turns, shorten_history(turns, protect=frozenset()) or turns
        )

    def _with_turns(self, before: list[Message], after: list[Message]) -> RagRequest:
        if before == after:
            return self
        return replace(self, history=_formatted(after), conversation_cut=True)
