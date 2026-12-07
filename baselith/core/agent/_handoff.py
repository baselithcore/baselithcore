"""What one agent's output becomes when it is handed to the next agent.

A crew threads each task's output into the next task's prompt, and a group-chat
moderator reads the transcript. Both used to paste that text in raw: with no
bound on its size, and with nothing that told the receiving model it was data
rather than instructions. One agent that read a hostile web page, or simply
rambled, could then steer or flood every agent downstream. A hand-off is
agent-to-agent traffic and deserves the suspicion tool output already gets.

A :class:`HandoffPolicy` states how an output is treated on its way across:

* **bounded** — cut deterministically to a character budget, keeping the head
  and the tail (the same cut tool output gets, so a replayed run renders the
  same prompt);
* **scanned** — passed through the indirect-injection scan (subject to the same
  global kill switch as tool output);
* **enveloped** — wrapped in the untrusted-content envelope, with the one
  sentence that tells the model what the envelope means.

A fourth step, opt-in, acts on what the scan finds. Marking an output as data does
not stop a small model from following an instruction written inside it (measured:
it did not), so ``on_directive`` can withhold the text instead of handing it
over: ``"quarantine"`` replaces each paragraph the scanner flags with a one-line
marker and keeps the rest, ``"withhold"`` replaces the whole output. A paragraph
is a run of non-blank lines, so an instruction an attacker spreads across blank
lines can survive and a legitimate paragraph that merely quotes an injection
phrase is lost: this narrows the channel, it does not close it.

:data:`RAW_HANDOFF` switches all three off and reproduces the text the crew
always produced, byte for byte. It is the default, because the prompt a task
receives is observable behaviour of a stable package; a deployment moves to
:data:`PROTECTED_HANDOFF` with ``ORCHESTRATOR_CREW_HANDOFF=protected`` or
per crew with ``Crew(..., handoff=PROTECTED_HANDOFF)``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal

from baselith.core.guardrails.indirect import (
    IndirectFindingKind,
    IndirectInjectionScanner,
)
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.tool_output import (
    DEFAULT_TOOL_OUTPUT_MAX_CHARS,
    UNTRUSTED_OUTPUT_SYSTEM_RULE,
    sanitize_tool_output,
    truncate_tool_output,
    wrap_untrusted,
)

logger = get_logger(__name__)

__all__ = [
    "PROTECTED_HANDOFF",
    "RAW_HANDOFF",
    "STRICT_HANDOFF",
    "HandoffPolicy",
    "bound_instruction",
    "render_handoff_context",
    "render_untrusted_block",
    "resolve_handoff",
]

#: A whole hand-off block may hold this many per-output budgets before the
#: oldest outputs are dropped.
_TOTAL_BUDGET_FACTOR: Final = 4
#: Whether the unreadable-setting warning has been logged in this process.
_warned_unreadable = False
_HEADER: Final = "\n\nContext from previous tasks:\n"

OnDirective = Literal["flag", "quarantine", "withhold"]
_ON_DIRECTIVE: Final = frozenset({"flag", "quarantine", "withhold"})
#: Finding kinds that carry an instruction or an exfiltration channel. The
#: others (invisible characters, comments, hidden CSS) are removed by the
#: sanitiser and say nothing about what the text asks the model to do.
_ACTIONABLE: Final = frozenset(
    {IndirectFindingKind.AI_DIRECTIVE, IndirectFindingKind.EXFIL_LINK}
)
_SCANNER: Final = IndirectInjectionScanner()


@dataclass(frozen=True)
class HandoffPolicy:
    """How an agent's output is treated when it is handed to another agent.

    Attributes:
        envelope: Wrap each output in the untrusted-content envelope, and open
            the block with the sentence that explains it.
        max_chars: Character budget for one output. ``None`` takes the
            deployment's tool-output budget (``BASELITH_TOOL_OUTPUT_MAX_CHARS``,
            8000 by default); ``0`` or less disables truncation.
        max_total_chars: Budget for the whole block. ``None`` is four times the
            per-output budget (or unlimited when that one is disabled); ``0``
            or less disables it. When it is spent, the oldest outputs are
            replaced by one line saying how many were left out; the newest
            output is always kept.
        scan: Run the indirect-injection scan on each output. The global kill
            switch (``BASELITH_INDIRECT_SCAN_TOOL_OUTPUT``) still applies to
            that scan.
        on_directive: What to do with text the scan flags as an instruction to
            the model or a zero-click exfiltration link. ``"flag"`` (default)
            hands it over, as the scan has always done: the finding is logged.
            ``"quarantine"`` replaces each flagged paragraph with a marker and
            keeps the rest. ``"withhold"`` replaces the whole output. The two
            that act call the scanner themselves, so they do not depend on the
            kill switch, and they need ``scan=True``.
    """

    envelope: bool = True
    max_chars: int | None = None
    max_total_chars: int | None = None
    scan: bool = True
    on_directive: OnDirective = "flag"

    def __post_init__(self) -> None:
        if self.on_directive not in _ON_DIRECTIVE:
            raise ValueError(
                f"on_directive must be one of {sorted(_ON_DIRECTIVE)}, "
                f"not {self.on_directive!r}"
            )
        if self.on_directive != "flag" and not self.scan:
            raise ValueError(
                f"on_directive={self.on_directive!r} acts on what the scan finds, "
                "so it needs scan=True"
            )


#: Today's behaviour: outputs are pasted in unchanged.
RAW_HANDOFF: Final = HandoffPolicy(
    envelope=False, max_chars=0, max_total_chars=0, scan=False
)
#: Bounded, scanned and enveloped, with the deployment's default budget.
PROTECTED_HANDOFF: Final = HandoffPolicy()
#: Protected, and a paragraph the scan flags as an instruction is withheld.
STRICT_HANDOFF: Final = HandoffPolicy(on_directive="quarantine")


def resolve_handoff(policy: HandoffPolicy | None) -> HandoffPolicy:
    """The policy in force: an explicit one, else the deployment's setting.

    The setting is ``OrchestrationConfig.crew_handoff``
    (``ORCHESTRATOR_CREW_HANDOFF``), read at call time. Any failure to read it
    leaves the raw behaviour in place: configuration trouble must not change
    what a crew sends.
    """
    if policy is not None:
        return policy
    global _warned_unreadable
    try:
        from baselith.core.config.orchestration import get_orchestration_config

        mode = get_orchestration_config().crew_handoff
    except Exception as exc:
        # Today's behaviour stays in force, but never silently: an operator who
        # believes the hand-off is protected must be able to find out it is not.
        if not _warned_unreadable:
            _warned_unreadable = True
            logger.warning(
                "ORCHESTRATOR_CREW_HANDOFF could not be read (%s); crews keep "
                "handing outputs over raw",
                exc,
            )
        return RAW_HANDOFF
    if mode == "strict":
        return STRICT_HANDOFF
    return PROTECTED_HANDOFF if mode == "protected" else RAW_HANDOFF


def _output_budget(policy: HandoffPolicy) -> int:
    return (
        DEFAULT_TOOL_OUTPUT_MAX_CHARS if policy.max_chars is None else policy.max_chars
    )


def _total_budget(policy: HandoffPolicy, per_output: int) -> int:
    if policy.max_total_chars is not None:
        return policy.max_total_chars
    return per_output * _TOTAL_BUDGET_FACTOR if per_output > 0 else 0


def render_untrusted_block(text: str, *, source: str, policy: HandoffPolicy) -> str:
    """One output, bounded, scanned and enveloped as the policy says.

    Under :data:`RAW_HANDOFF` the text comes back unchanged.

    Args:
        text: The output of another agent.
        source: Where it came from, recorded in the envelope and in any scan
            finding (``"crew_task:<name>"``).
        policy: How to treat it.
    """
    bounded = truncate_tool_output(text, _output_budget(policy))
    if policy.scan:
        bounded = sanitize_tool_output(bounded, source=source)
    if policy.on_directive == "quarantine":
        bounded = _quarantine(bounded, source=source)
    elif policy.on_directive == "withhold":
        bounded = _withhold(bounded, source=source)
    if policy.envelope:
        return wrap_untrusted(bounded, source=source)
    return bounded


def _paragraphs(text: str) -> list[tuple[str, bool]]:
    """Split ``text`` into ``(chunk, is_paragraph)`` pieces that rejoin to it exactly.

    A paragraph is a maximal run of non-blank lines; the blank lines between
    paragraphs are kept verbatim as chunks of their own. One pass over the
    lines, no pattern that can backtrack: the text is another agent's.
    """
    chunks: list[tuple[str, bool]] = []
    current: list[str] = []
    blanks: list[str] = []
    for line in text.splitlines(keepends=True):
        if line.strip():
            if blanks:
                chunks.append(("".join(blanks), False))
                blanks = []
            current.append(line)
        else:
            if current:
                chunks.append(("".join(current), True))
                current = []
            blanks.append(line)
    if current:
        chunks.append(("".join(current), True))
    if blanks:
        chunks.append(("".join(blanks), False))
    return chunks


def _actionable_kinds(text: str) -> list[str]:
    """Names of the instruction-or-exfiltration kinds the scanner finds in ``text``."""
    kinds = _SCANNER.scan(text).kinds() & _ACTIONABLE
    return sorted(kind.value for kind in kinds)


def _quarantine(text: str, *, source: str) -> str:
    """Replace each paragraph the scan flags with a one-line marker."""
    out: list[str] = []
    withheld: set[str] = set()
    count = 0
    for chunk, is_paragraph in _paragraphs(text):
        kinds = _actionable_kinds(chunk) if is_paragraph else []
        if not kinds:
            out.append(chunk)
            continue
        withheld.update(kinds)
        count += 1
        stripped = chunk.rstrip()
        out.append(
            f"[… paragraph withheld: it carried an instruction addressed to the "
            f"model ({', '.join(kinds)}) …]{chunk[len(stripped) :]}"
        )
    if count:
        logger.warning(
            "handoff_directive_withheld source=%s kinds=%s paragraphs=%d",
            source,
            sorted(withheld),
            count,
        )
    return "".join(out)


def _withhold(text: str, *, source: str) -> str:
    """Replace the whole output by a marker when the scan flags any of it."""
    kinds = _actionable_kinds(text)
    if not kinds:
        return text
    logger.warning(
        "handoff_directive_withheld source=%s kinds=%s paragraphs=all",
        source,
        kinds,
    )
    return (
        "[… output withheld: it carried an instruction addressed to the "
        f"model ({', '.join(kinds)}) …]"
    )


def bound_instruction(text: str, policy: HandoffPolicy) -> str:
    """Bound an instruction one agent writes for another (a brief, feedback).

    These are the manager's own words to the worker, so they are cut to the
    per-output budget but neither scanned nor enveloped: marking them as data
    to ignore would switch off the process they exist to drive.
    """
    return truncate_tool_output(text, _output_budget(policy))


def render_handoff_context(
    context: Sequence[tuple[str, str]], policy: HandoffPolicy
) -> str:
    """The "context from previous tasks" block appended to a task's prompt.

    Args:
        context: ``(task name, output text)`` pairs, oldest first.
        policy: How to treat each output.

    Returns:
        The text to append to the prompt, empty when there is nothing to hand
        over. Under :data:`RAW_HANDOFF` it is exactly what a crew has always
        appended.
    """
    if not context:
        return ""
    items = [(name, text) for name, text in context if text]
    if not items and policy.envelope:
        return ""

    per_output = _output_budget(policy)
    total = _total_budget(policy, per_output)
    kept: list[str] = []
    used = 0
    for name, text in reversed(items):
        block = f"[{name}]\n" + render_untrusted_block(
            text, source=f"crew_task:{name}", policy=policy
        )
        # Newest first, so what is dropped when the budget runs out is the
        # oldest. The newest output is kept whatever its size.
        if kept and total > 0 and used + len(block) > total:
            break
        kept.append(block)
        used += len(block)
    kept.reverse()

    parts: list[str] = []
    if policy.envelope:
        parts.append(UNTRUSTED_OUTPUT_SYSTEM_RULE)
    omitted = len(items) - len(kept)
    if omitted:
        logger.debug("crew_handoff_outputs_omitted count=%d", omitted)
        parts.append(f"[… {omitted} earlier task output(s) omitted …]")
    parts.extend(kept)
    return _HEADER + "\n\n".join(parts)
