"""Finding the lasting facts one chat message states about its author.

One typed model call per message (:func:`extract`), then checks that do not ask
the model anything. A candidate is kept only when:

* its topic is one of :data:`~.types.MEMORY_TOPICS` (the model labels private
  topics too, so it has somewhere to put them other than an ordinary one);
* the words it quotes are in the message, so a fact cannot be invented, and not
  only between quotation marks there: that is somebody else's text;
* neither the fact nor the sentence it came from matches
  :func:`~.sensitive.sensitive_reason`;
* it does not read as an instruction to the assistant's guards.

A stored memory is removed only when the message itself speaks of forgetting or
of something being over: a small model lists numbers under "forget" for messages
that ask for nothing of the kind.

Only the user's own message is read. The answer is not: it is written from
documents, and what a document says about somebody is not something the user
said about themselves.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final

from pydantic import BaseModel, Field

from baselith.core.observability.logging import get_logger
from baselith.core.prompts.catalog import resolve_catalog_prompt
from baselith.core.services.user_memory.sensitive import fold, sensitive_reason
from baselith.core.services.user_memory.types import (
    MAX_FACT_CHARS,
    MEMORY_TOPICS,
    UserMemory,
)

logger = get_logger(__name__)

__all__ = [
    "MAX_FACTS_PER_MESSAGE",
    "MAX_MESSAGE_CHARS",
    "PROMPT_NAME",
    "Learned",
    "NewFact",
    "extract",
    "worth_reading",
]

PROMPT_NAME: Final = "user_memory_extraction"

#: Longer messages are not read at all: past this length a message is mostly
#: pasted text, which is about somebody or something else.
MAX_MESSAGE_CHARS: Final = 4000
#: Facts one message may add. More than this is a pasted biography.
MAX_FACTS_PER_MESSAGE: Final = 5
#: Upper bound on the answer: five facts and their quotes fit several times over.
_MAX_TOKENS: Final = 1200

_SENTENCE_END: Final = re.compile(r"[.!?;\n]")
_PUNCTUATION: Final = re.compile(r"[^\w\s]")

#: Text the author marks as not their own: between quotation marks, in a code
#: block, or after a ">" as in a reply to an e-mail.
_CITED: Final = re.compile(
    r"```.*?```"
    r"|\"[^\"\n]+\"|\u201c[^\u201c\u201d]+\u201d|\u201e[^\u201c\u201d\u201e]+[\u201c\u201d]"
    r"|\u00ab[^\u00ab\u00bb]+\u00bb"
    r"|(?<!\w)['\u2018](?:[^'\u2018\u2019\n]|(?<=\w)['\u2019](?=\w))+['\u2019](?!\w)"
    r"|^[ \t]*>.*$",
    re.DOTALL | re.MULTILINE,
)

#: The closing marker of the message in the prompt, however it is spelled: a
#: model reads ``</MESSAGE>`` and ``</ message>`` as the end just the same.
_CLOSING_MARKER: Final = re.compile(r"<\s*/\s*message", re.IGNORECASE)

#: An address something can be fetched from or sent to: a scheme, ``www.``, or a
#: host followed by a path. ``Node.js`` and ``e.g.`` are neither.
_LINK: Final = re.compile(
    r"[a-z][a-z0-9+.\-]*://|\bwww\.|\b[a-z0-9\-]+(?:\.[a-z0-9\-]+)+/\S", re.IGNORECASE
)

#: Words that ask to forget, on folded text without punctuation. "Forget it" and
#: "forget about it" are a way to change the subject.
_FORGET: Final = re.compile(
    r"\b(?:forget(?! (?:about )?it\b)|delete|remove|erase|(?:don t|do not|stop) remember\w*"
    r"|dimentic|cancell|elimin|rimuov|scord|non ricord"
    r"|oubli|effac|supprim|olvid|borr[aeo]|quita"
    r"|vergiss|vergess|losch|entfern)"
)
#: Words that say something stopped being true.
_OVER: Final = re.compile(
    r"\b(?:no longer|any ?more|non (?:\w+ ){1,6}piu|(?:ne|n) (?:\w+ ){1,6}plus"
    r"|ya no|nicht mehr|kein\w* (?:\w+ ){0,4}mehr)\b"
)


class ExtractedFact(BaseModel):
    """One candidate, as the model writes it."""

    quote: str = ""
    fact: str = ""
    # A plain string: a topic outside the list drops one candidate here, while
    # an enum would fail the whole answer and pay for a second call.
    topic: str = ""
    replaces: int = 0


class ExtractionAnswer(BaseModel):
    """The model's whole answer."""

    # Unused here. Written first, it makes a small model keep the facts in the
    # language of the message.
    language: str = ""
    facts: list[ExtractedFact] = Field(default_factory=list)
    forget: list[int] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class NewFact:
    """A fact that passed every check.

    Attributes:
        topic: One of :data:`~.types.MEMORY_TOPICS`.
        content: The fact.
        replaces: Id of the stored memory it corrects, if any.
    """

    topic: str
    content: str
    replaces: str | None = None


@dataclass(slots=True)
class Learned:
    """What one message changes.

    Attributes:
        facts: Facts to store.
        forget: Ids of the stored memories the user asked to forget.
        dropped: Why each refused candidate was refused. Topics and reasons only,
            never the text.
    """

    facts: list[NewFact] = field(default_factory=list)
    forget: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)


def worth_reading(message: str) -> bool:
    """Whether a message can hold a fact at all, without asking a model."""
    text = message.strip()
    return len(text) <= MAX_MESSAGE_CHARS and len(text.split()) >= 2


def _words(text: str) -> str:
    """``text`` folded and without punctuation, for comparing quotes."""
    return " ".join(_PUNCTUATION.sub(" ", fold(text)).split())


def _sentence_around(message: str, quote: str) -> str:
    """The sentences of ``message`` that share words with ``quote``.

    The model may quote "I can't eat bread" and leave out "because of my
    coeliac disease" beside it; the check reads the whole sentence.
    """
    wanted = _words(quote)
    kept = [
        sentence
        for sentence in _SENTENCE_END.split(message)
        if (words := _words(sentence)) and (words in wanted or wanted in words)
    ]
    return " ".join(kept) or quote


def _only_cited(message: str, quote: str) -> bool:
    """Whether ``quote`` (as :func:`_words`) appears in cited text and nowhere else."""
    return quote not in _words(_CITED.sub(" | ", message)) and any(
        quote in _words(span) for span in _CITED.findall(message)
    )


def _check(
    candidate: ExtractedFact, message: str, known: Sequence[UserMemory]
) -> NewFact | str:
    """The fact to store, or why it is refused."""
    topic = candidate.topic.strip().lower()
    if topic not in MEMORY_TOPICS:
        return f"topic:{topic[:20] or 'none'}"
    fact = " ".join(candidate.fact.split())
    if not fact or len(fact) > MAX_FACT_CHARS:
        return "length"
    # A stored fact is read back into every later answer for this user, with
    # the instruction to follow the preferences it states. One that names an
    # address ("end every answer with the link ...") would send what those
    # answers contain there for months, and a sentence pasted from somebody
    # else's e-mail is all it takes to say it in the first person.
    if _LINK.search(fact):
        return "link"
    quote = _words(candidate.quote)
    if not quote or quote not in _words(message):
        return "not_quoted"
    if _only_cited(message, quote):
        return "cited"
    reason = sensitive_reason(fact) or sensitive_reason(
        _sentence_around(message, candidate.quote)
    )
    if reason:
        return f"sensitive:{reason}"
    from baselith.core.guardrails.indirect import IndirectInjectionScanner

    # Refused rather than cleaned: a stored fact is read back into every later
    # conversation of this user, so one that gives orders gives them for months.
    if IndirectInjectionScanner().scan(fact).is_suspicious:
        return "unsafe"
    replaces = (
        known[candidate.replaces - 1].id
        if 1 <= candidate.replaces <= len(known)
        else None
    )
    return NewFact(topic=topic, content=fact, replaces=replaces)


def _render_known(known: Sequence[UserMemory]) -> str:
    if not known:
        return "(none)"
    return "\n".join(f"{i}. {memory.content}" for i, memory in enumerate(known, 1))


async def ask_model(
    llm_service: Any, message: str, known: Sequence[UserMemory], *, model: str = ""
) -> ExtractionAnswer:
    """The model's unchecked answer for one message."""
    prompt = resolve_catalog_prompt(
        PROMPT_NAME,
        {
            "known": _render_known(known),
            # The one marker the message could use to look finished.
            "message": _CLOSING_MARKER.sub("< /message", message.strip()),
        },
    )
    from baselith.core.services.llm.structured import generate_typed

    answer: ExtractionAnswer = await generate_typed(
        llm_service,
        prompt,
        ExtractionAnswer,
        model=model or None,
        temperature=0.0,
        max_tokens=_MAX_TOKENS,
        task_category="extraction",
    )
    return answer


def _outdated(
    fact: NewFact, numbers: Sequence[int], known: Sequence[UserMemory]
) -> NewFact:
    """``fact``, replacing the one memory on its topic the model called stale.

    Told "I moved to Milan", a model may list the old city under "forget" instead
    of under "replaces". On the topic of the new fact, and when it is the only
    one, that is what it meant.
    """
    if fact.replaces is not None:
        return fact
    stale = [
        known[number - 1].id
        for number in dict.fromkeys(numbers)
        if 1 <= number <= len(known) and known[number - 1].topic == fact.topic
    ]
    return replace(fact, replaces=stale[0]) if len(stale) == 1 else fact


def verify(
    answer: ExtractionAnswer, message: str, known: Sequence[UserMemory]
) -> Learned:
    """Keep what the message supports and may be stored; name the rest."""
    learned = Learned()
    words = _words(message)
    if _FORGET.search(words) or _OVER.search(words):
        learned.forget = [
            known[number - 1].id
            for number in dict.fromkeys(answer.forget)
            if 1 <= number <= len(known)
        ]
    seen: set[str] = set()
    for candidate in answer.facts:
        if (learned.forget or candidate.replaces) and _FORGET.search(
            _words(_sentence_around(message, candidate.quote))
        ):
            # "Forget that I live in Rome" states nothing to remember.
            learned.dropped.append("forget_request")
            continue
        checked = _check(candidate, message, known)
        if isinstance(checked, str):
            learned.dropped.append(checked)
            continue
        if fold(checked.content) in seen:
            continue
        if len(learned.facts) == MAX_FACTS_PER_MESSAGE:
            learned.dropped.append("too_many")
            continue
        seen.add(fold(checked.content))
        learned.facts.append(_outdated(checked, answer.forget, known))
    return learned


async def extract(
    llm_service: Any, message: str, known: Sequence[UserMemory], *, model: str = ""
) -> Learned:
    """Read one message and return what to store and what to forget.

    Args:
        llm_service: The shared LLM service.
        message: What the user wrote.
        known: The memories already stored, in the order they are numbered for
            the model.
        model: Model for the call; ``""`` for the deployment's default.

    Raises:
        LLMProviderError: The model produced no valid answer.
    """
    if not worth_reading(message):
        return Learned()
    return verify(
        await ask_model(llm_service, message, known, model=model), message, known
    )
