"""Model-written search query for a follow-up question (``CHAT_QUERY_CONDENSATION=llm``).

A short follow-up ("and the second one?") searches a knowledge base badly: it
has none of the topic of the question before it. ``concat`` borrows that topic
word for word. This module asks a model to write the question again as one
standalone search query, which also resolves a pronoun or an omitted subject
that the previous question alone would not.

The price is one small model call on the critical path of every follow-up, so
everything around it is bounded and fails open:

* the call is capped in tokens and in time, and runs at temperature 0;
* the history it reads is untrusted (an earlier answer can quote a document),
  so it goes in sealed, through the same scan and envelope as the answer prompt;
* the reply is accepted only when it is one non-empty printable line of a
  bounded length, and it is used for the search alone, never put in the answer
  prompt, which keeps the question as the user typed it;
* a timeout, a provider error, a budget error or a rejected reply all end the
  same way: the question is searched as typed, and a counter says so.

Lives next to the handler and is imported by it only when the setting is
``llm``, so a deployment that keeps condensation off or on ``concat`` never
loads it.
"""

from __future__ import annotations

import asyncio
from typing import Any, Final

from baselith.core.observability import telemetry
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.handlers.rag_prompt import _TURN_SEPARATOR
from baselith.core.orchestration.history_context import render_history_context
from baselith.core.orchestration.tool_output import UNTRUSTED_OUTPUT_SYSTEM_RULE

logger = get_logger(__name__)

#: Output cap of the rewrite call: a search query is a line, not an answer.
REWRITE_MAX_TOKENS: Final = 96
#: A reply longer than this is not a search query and is not used.
REWRITE_MAX_CHARS: Final = 512
#: Cost-routing hint: a rewrite needs the cheap tier, not the reasoning one.
REWRITE_TASK_CATEGORY: Final = "classification"
#: The model reads at most this much of the end of the history (about the last
#: few turns): a follow-up refers to what was just said, and the call is billed
#: by input tokens. Kept under ``rag.SCAN_OFFLOAD_CHARS`` so the injection scan
#: of the sealed history stays cheap enough to run on the event loop.
HISTORY_TAIL_CHARS: Final = 2000

#: Surrounding quote pairs a model adds despite being told not to.
_QUOTE_PAIRS: Final = {'"': '"', "'": "'", "`": "`", "“": "”"}

REWRITE_SYSTEM_PROMPT: Final = (
    "You rewrite the user's latest question as one self-contained search query "
    "for a document knowledge base. Use the conversation history only to "
    "resolve what the question leaves out: a pronoun, an omitted subject, "
    '"the second one". Keep the language of the question. If the question '
    "already stands on its own, repeat it unchanged. Reply with the query "
    "alone: one line, no quotes, no explanation, never an answer.\n\n"
    + UNTRUSTED_OUTPUT_SYSTEM_RULE
)


def recent_turns(history_text: str, limit: int = HISTORY_TAIL_CHARS) -> str:
    """The end of the formatted history, starting on a turn boundary.

    Args:
        history_text: The history as the chat service formats it.
        limit: The most characters to keep.

    Returns:
        ``history_text`` itself when it fits; otherwise its last ``limit``
        characters, moved forward to the next ``User:`` turn when there is one
        so the model never reads half of a sentence as the start of a turn.
    """
    if len(history_text) <= limit:
        return history_text
    tail = history_text[-limit:]
    boundary = tail.find(_TURN_SEPARATOR)
    if boundary < 0:
        return tail
    return tail[boundary + len(_TURN_SEPARATOR) - len("User: ") :]


def accept_rewrite(reply: object) -> str | None:
    """The search query in a model reply, or ``None`` when it is not one.

    A reply is accepted when it is a non-empty string of at most
    :data:`REWRITE_MAX_CHARS` printable characters on a single line. One pair of
    surrounding quotes is removed. Anything else (a refusal that runs on, an
    explanation, a list, control or zero-width characters) is not a query and
    the caller searches with the question as typed.

    Args:
        reply: What the model returned.

    Returns:
        The query, or ``None``.
    """
    if not isinstance(reply, str):
        return None
    text = reply.strip()
    if len(text) >= 2 and _QUOTE_PAIRS.get(text[0]) == text[-1]:
        text = text[1:-1].strip()
    if not text or len(text) > REWRITE_MAX_CHARS or not text.isprintable():
        return None
    return text  # isprintable() is False for a newline, so it is a single line


def build_rewrite_prompt(query: str, history_text: str) -> str:
    """The user prompt of the rewrite call: sealed history, then the question.

    Args:
        query: The user's question as typed.
        history_text: The formatted history.

    Returns:
        The prompt text.
    """
    history = render_history_context(recent_turns(history_text))
    return (
        f"Conversation so far:\n{history}\n\n"
        f"Latest question: {query}\n\n"
        "Standalone search query:"
    )


async def rewrite_query(
    llm_service: Any,
    query: str,
    history_text: str,
    *,
    model: str = "",
    timeout_seconds: float = 5.0,
) -> str:
    """The text to search with for ``query``, written by a model.

    Never raises for a model-side reason: the worst case is ``query`` itself.
    Cancellation is not swallowed.

    Counters (``telemetry``): ``rag.condense_llm`` for a rewrite that was
    used, ``rag.condense_rejected`` for a reply that was not a query,
    ``rag.condense_failed`` for a timeout or an error.

    Args:
        llm_service: Anything with ``generate_response`` (the chat LLM service).
        query: The user's question as typed.
        history_text: The formatted history; the caller has already checked
            that there is some and that the question is short.
        model: Model for the call; ``""`` for the deployment default.
        timeout_seconds: How long the call may take.

    Returns:
        The rewritten query, or ``query`` unchanged.
    """
    try:
        reply = await asyncio.wait_for(
            llm_service.generate_response(
                build_rewrite_prompt(query, history_text),
                model=model or None,
                system_prompt=REWRITE_SYSTEM_PROMPT,
                temperature=0.0,
                max_tokens=REWRITE_MAX_TOKENS,
                task_category=REWRITE_TASK_CATEGORY,
            ),
            timeout=timeout_seconds,
        )
    except Exception as exc:  # timeout, provider error, budget: all fail open
        telemetry.increment("rag.condense_failed")
        logger.warning(
            "rag_query_rewrite_failed error=%s; searching with the question as typed",
            type(exc).__name__,
        )
        return query
    rewritten = accept_rewrite(reply)
    if rewritten is None:
        telemetry.increment("rag.condense_rejected")
        logger.warning(
            "rag_query_rewrite_rejected; searching with the question as typed"
        )
        return query
    telemetry.increment("rag.condense_llm")
    return rewritten


__all__ = [
    "HISTORY_TAIL_CHARS",
    "REWRITE_MAX_CHARS",
    "REWRITE_MAX_TOKENS",
    "REWRITE_SYSTEM_PROMPT",
    "REWRITE_TASK_CATEGORY",
    "accept_rewrite",
    "build_rewrite_prompt",
    "recent_turns",
    "rewrite_query",
]
