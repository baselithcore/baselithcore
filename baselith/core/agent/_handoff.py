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

A setting that is *set* to something that names no mode (``stict``) is not
silently read as the default: the component that would have read it refuses to
be built with :class:`HandoffConfigError`. An unset or blank variable is the
default, as ever.
"""

from __future__ import annotations

import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

from pydantic import ValidationError

from baselith.core.agent._handoff_scan import quarantine, withhold
from baselith.core.exceptions import BaselithError
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.tool_output import (
    DEFAULT_TOOL_OUTPUT_MAX_CHARS,
    UNTRUSTED_OUTPUT_SYSTEM_RULE,
    sanitize_tool_output,
    truncate_tool_output,
    wrap_untrusted,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.config.orchestration import OrchestrationConfig

logger = get_logger(__name__)

__all__ = [
    "FALLBACK_MODE",
    "HANDOFF_MODES",
    "PROTECTED_HANDOFF",
    "RAW_HANDOFF",
    "STRICT_HANDOFF",
    "HandoffConfigError",
    "HandoffPolicy",
    "bound_instruction",
    "check_handoff_setting",
    "configured_handoff_mode",
    "handoff_for_mode",
    "render_handoff_context",
    "render_untrusted_block",
    "resolve_handoff",
]

#: The mode crews use when the setting cannot be read: the one the package
#: ships as its default.
FALLBACK_MODE: Final = "raw"
#: The names ``ORCHESTRATOR_CREW_HANDOFF`` accepts (a test keeps this in step
#: with the setting's own type).
HANDOFF_MODES: Final = ("raw", "protected", "strict")
_SETTING: Final = "ORCHESTRATOR_CREW_HANDOFF"
#: A whole hand-off block may hold this many per-output budgets before the
#: oldest outputs are dropped.
_TOTAL_BUDGET_FACTOR: Final = 4
#: Whether the unreadable-setting warning has been logged in this process.
_warned_unreadable = False
#: Whether the announcement of the coming default has been made in this process.
_announced_default = False
_HEADER: Final = "\n\nContext from previous tasks:\n"

OnDirective = Literal["flag", "quarantine", "withhold"]
_ON_DIRECTIVE: Final = frozenset({"flag", "quarantine", "withhold"})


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


def handoff_for_mode(mode: str) -> HandoffPolicy:
    """The policy a mode name stands for.

    ``raw`` and ``strict`` are themselves; anything else, a name this release
    does not know included, is the protected policy: a name that cannot be read
    must not switch the protection off.
    """
    if mode == "raw":
        return RAW_HANDOFF
    if mode == "strict":
        return STRICT_HANDOFF
    return PROTECTED_HANDOFF


class HandoffConfigError(BaselithError, ValueError):
    """``ORCHESTRATOR_CREW_HANDOFF`` is set to a value that names no hand-off mode.

    Raised when a crew or a group-chat moderator that would read the setting is
    built (and again if one that was built earlier reads it). The setting is a
    security control: a typo that quietly fell back to ``raw`` left an operator
    believing outputs were scanned while they were not.
    """


def _unreadable_value(exc: ValidationError) -> str | None:
    """The value the operator gave the setting, when that is what failed.

    ``None`` when the failure is any other field's, or when the value is blank:
    a variable passed through as ``VAR=`` is an unset one, not a typo.
    """
    for error in exc.errors():
        location = error.get("loc", ())
        value = error.get("input")
        if location[:1] == ("crew_handoff",) and isinstance(value, str):
            return value if value.strip() else None
    return None


def _orchestration_config() -> OrchestrationConfig:
    """The orchestration configuration, with a bad hand-off value made explicit.

    Raises:
        HandoffConfigError: The setting is set to something unreadable.
    """
    from baselith.core.config.orchestration import get_orchestration_config

    try:
        return get_orchestration_config()
    except ValidationError as exc:
        value = _unreadable_value(exc)
        if value is None:
            raise
        shown = value if len(value) <= 40 else f"{value[:37]}..."
        raise HandoffConfigError(
            f"{_SETTING}={shown!r} is not a hand-off mode. Use one of "
            f"{', '.join(HANDOFF_MODES)}, or unset it to take the default "
            f"({FALLBACK_MODE!r}). Refusing to continue: reading it as "
            f"{FALLBACK_MODE!r} would leave outputs unscanned in a deployment "
            f"that asked for protection."
        ) from exc


def check_handoff_setting() -> None:
    """Refuse a hand-off setting that is set and unreadable.

    Called where a crew or a moderator is built without a policy of its own, so
    a typo stops the deployment at startup instead of surfacing on the first
    run. An unset or blank variable passes, and so does a configuration layer
    that cannot be loaded at all: :func:`configured_handoff_mode` reports that
    one, once, when a mode is actually needed.

    Raises:
        HandoffConfigError: ``ORCHESTRATOR_CREW_HANDOFF`` is set to a value
            that is not one of :data:`HANDOFF_MODES`.
    """
    try:
        _orchestration_config()
    except HandoffConfigError:
        raise
    except Exception as exc:
        logger.debug("handoff_setting_unchecked error=%s", type(exc).__name__)


def configured_handoff_mode() -> tuple[str, bool]:
    """The deployment's hand-off mode, and whether an operator set it.

    The setting is ``OrchestrationConfig.crew_handoff``
    (``ORCHESTRATOR_CREW_HANDOFF``), read at call time. A configuration layer
    that cannot be loaded gives :data:`FALLBACK_MODE`, once with a warning, and
    is never reported as set: trouble elsewhere in the configuration must not
    change what a crew sends, and an operator who believes the hand-off is
    protected must be able to find out that it is not. A hand-off setting that
    is itself set to an unreadable value is different: it is refused.

    Returns:
        ``(mode, explicit)``. ``explicit`` is ``False`` when the value is the
        package's own default.

    Raises:
        HandoffConfigError: ``ORCHESTRATOR_CREW_HANDOFF`` is set to a value
            that is not one of :data:`HANDOFF_MODES`.
    """
    global _warned_unreadable
    try:
        config = _orchestration_config()
        mode = str(config.crew_handoff)
    except HandoffConfigError:
        raise
    except Exception as exc:
        if not _warned_unreadable:
            _warned_unreadable = True
            logger.warning(
                "%s could not be read (%s); crews hand outputs over as %r",
                _SETTING,
                exc,
                FALLBACK_MODE,
            )
        return FALLBACK_MODE, False
    explicit = "crew_handoff" in getattr(config, "model_fields_set", ())
    if not explicit:
        _announce_default(mode)
    return mode, explicit


def _announce_default(mode: str) -> None:
    """Tell a deployment that relies on the default that the default will change.

    Once per process, and only for a deployment that never chose: a setting, or
    a policy given to a crew, is a choice and is left alone. Nothing about what
    a crew sends changes here; the announcement is the first step of changing
    the default, which the versioning policy stages like a removal.
    """
    global _announced_default
    if _announced_default:
        return
    _announced_default = True
    message = (
        f"ORCHESTRATOR_CREW_HANDOFF is not set, so crews hand one task's output "
        f"to the next as {mode!r}. From 2.0 the default is 'protected': the "
        f"output is bounded, scanned and marked as data. Choose now: "
        f"ORCHESTRATOR_CREW_HANDOFF=raw keeps this behaviour, "
        f"ORCHESTRATOR_CREW_HANDOFF=protected adopts the new one."
    )
    logger.warning(message)
    try:
        warnings.warn(message, DeprecationWarning, stacklevel=4)
    except DeprecationWarning:
        # A process that turns warnings into errors asked for the failure of
        # code that deprecates something, not for a crew that cannot run: the
        # log line above has already said it.
        pass


def resolve_handoff(policy: HandoffPolicy | None) -> HandoffPolicy:
    """The policy in force: an explicit one, else the deployment's setting."""
    if policy is not None:
        return policy
    return handoff_for_mode(configured_handoff_mode()[0])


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
    budget = _output_budget(policy)
    bounded = truncate_tool_output(text, budget)
    if bounded != text:
        # The next task gets head and tail only. Say so where an operator
        # looks, with the sizes, instead of leaving a marker in a prompt.
        logger.info(
            "handoff_output_truncated source=%s chars=%d budget=%d",
            source,
            len(text),
            budget,
        )
    if policy.scan:
        bounded = sanitize_tool_output(bounded, source=source)
    if policy.on_directive == "quarantine":
        bounded = quarantine(bounded, source=source)
    elif policy.on_directive == "withhold":
        bounded = withhold(bounded, source=source)
    if policy.envelope:
        return wrap_untrusted(bounded, source=source)
    return bounded


def bound_instruction(
    text: str, policy: HandoffPolicy, *, source: str = "crew_manager"
) -> str:
    """Bound an instruction one agent writes for another (a brief, feedback).

    These are the manager's own words to the worker, so they are cut to the
    per-output budget but never enveloped: marking them as data to ignore
    would switch off the process they exist to drive. Under a policy that acts
    on what the scan finds (``strict``) they are scanned like any other output,
    because a manager that read a hostile deliverable can copy its instruction
    into the brief it writes: a paragraph the scan flags is replaced by a
    marker and the rest is kept, whatever ``on_directive`` says (a brief erased
    whole would stop the delegation). ``raw`` and ``protected`` return the
    bounded text unscanned, as they always did.

    Args:
        text: What the manager wrote.
        policy: The hand-off in force.
        source: Where it came from, recorded in the log when a paragraph is
            withheld (``"crew_manager:brief"``).
    """
    bounded = truncate_tool_output(text, _output_budget(policy))
    if policy.on_directive != "flag":
        return quarantine(bounded, source=source)
    return bounded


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
