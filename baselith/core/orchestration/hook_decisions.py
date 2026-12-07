"""What a tool pre-hook can decide, and how its answer is read.

A pre-hook still vetoes by raising. :class:`ToolHookDenied` is the typed veto:
its ``reason`` and ``rule`` reach the ``tool.blocked`` audit record. A pre-hook
may also *return* obligations, singly or as a list/tuple:

- :class:`RequireApproval` — the call needs a human decision whatever the
  autonomy matrix says.
- :class:`RedactArgs` — the core masks these PII kinds in the real arguments
  before the call runs. A hook only ever sees a redacted view, so it names
  what to mask instead of handing back arguments rebuilt from that view.

Returning ``None`` allows. Anything else blocks the call: a hook whose answer
cannot be read is a policy that cannot be honoured, so it fails closed.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "HookArgsGrant",
    "PreHookOutcome",
    "RedactArgs",
    "RequireApproval",
    "ToolHookDecision",
    "ToolHookDenied",
    "collect_pre_hook_result",
]


#: Longest denial reason kept (characters), after masking.
MAX_DENIAL_REASON_CHARS = 500
#: Longest rule id kept (characters).
MAX_RULE_ID_CHARS = 200


class ToolHookDenied(PermissionError):
    """A pre-hook (or the hook machinery) refused the tool invocation.

    The reason is hook-authored text that reaches the audit trail, logs and the
    model's observation, so it is masked for credentials and PII, made a single
    line (no control characters) and capped; the rule id is made a single line
    and capped too.

    Attributes:
        reason: Why the call was refused (masked, single line, bounded).
        rule: Identifier of the policy rule that decided, when there is one.
    """

    def __init__(self, reason: str, *, rule: str | None = None) -> None:
        from baselith.core.orchestration.hook_redaction import (
            mask_view_text,
            single_line,
        )

        # The view pass, not the log pass: this text reaches the audit trail,
        # the log and the model, and a hook may quote what it saw in a view.
        self.reason = single_line(mask_view_text(str(reason)), MAX_DENIAL_REASON_CHARS)
        self.rule = (
            single_line(str(rule), MAX_RULE_ID_CHARS) if rule is not None else None
        )
        super().__init__(self.reason)


def _string_tuple(value: Any) -> tuple[str, ...]:
    """A single string or a sequence of strings, as a tuple."""
    if isinstance(value, str):
        return (value,)
    return tuple(value)


@dataclass(frozen=True)
class RequireApproval:
    """Obligation: a person must approve this call before it runs.

    Attributes:
        reason: Shown to the reviewer and joined into the approval request.
        rule: Identifier of the rule that asked; recorded on the audit trail
            under ``hook_rules`` and shown to the reviewer as the origin.
    """

    reason: str
    rule: str | None = None


@dataclass(frozen=True)
class RedactArgs:
    """Obligation: mask these PII kinds in the arguments that will run.

    Attributes:
        kinds: Keys of :data:`baselith.core.guardrails.config.PII_PATTERNS`
            (``email``, ``iban``…). An unknown kind denies the call.
        paths: Paths into the arguments, dotted (``recipient.email``,
            ``items.*.note``) or bracketed (``items[*].note``, ``cc[1]``);
            ``*`` matches any key or index, and a path naming a container
            covers every string beneath it. Empty means every string in the
            arguments. A path that selects nothing denies the call.
        reason: Why the hook asked. Kept for the hook's own bookkeeping; the
            audit trail records the rule and the kinds, not this text.
        rule: Identifier of the rule that asked; recorded under
            ``hook_rules``.
        require_match: Keyword-only. When True, a pass that masks nothing of
            this obligation's kinds in the real arguments **denies** the call
            (``ToolHookDenied`` with this ``rule``) instead of letting it run
            unchanged. For a hook that detected the data on its normalised
            view: the raw arguments may write it differently (invisible or
            fullwidth characters), and "redacted" must never be recorded for
            a call that went out unmasked. A value an earlier obligation of
            the same call already masked counts as matched.
    """

    kinds: tuple[str, ...]
    paths: tuple[str, ...] = field(default_factory=tuple)
    reason: str = ""
    rule: str | None = None
    require_match: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        # Frozen: normalise through object.__setattr__ so a caller may pass a
        # bare string or a list and still get a hashable, immutable value.
        object.__setattr__(self, "kinds", _string_tuple(self.kinds))
        object.__setattr__(self, "paths", _string_tuple(self.paths))


@dataclass(frozen=True)
class PreHookOutcome:
    """The obligations every matching pre-hook returned for one invocation.

    Attributes:
        approvals: Every :class:`RequireApproval`, in hook order.
        redactions: Every :class:`RedactArgs`, in hook order.
    """

    approvals: tuple[RequireApproval, ...] = ()
    redactions: tuple[RedactArgs, ...] = ()

    @property
    def empty(self) -> bool:
        """Whether no hook asked for anything."""
        return not self.approvals and not self.redactions


@dataclass(frozen=True)
class HookArgsGrant:
    """A definitive answer to "may this owner's hooks see argument views?".

    Attributes:
        granted: Whether the view is handed over.
        reason: Which condition decided (the failing one on a refusal).
    """

    granted: bool
    reason: str = ""


#: What a pre-hook may return. ``None`` allows.
ToolHookDecision = (
    RequireApproval | RedactArgs | Sequence[RequireApproval | RedactArgs] | None
)

_OBLIGATIONS = (RequireApproval, RedactArgs)


def collect_pre_hook_result(
    result: Any,
    tool_name: str,
    approvals: list[RequireApproval],
    redactions: list[RedactArgs],
) -> None:
    """Sort one pre-hook's return value into ``approvals`` / ``redactions``.

    Args:
        result: What the hook returned.
        tool_name: The tool being gated (for the refusal message).
        approvals: Collected approval obligations, appended to.
        redactions: Collected redaction obligations, appended to.

    Raises:
        ToolHookDenied: The value is neither ``None``, an obligation, nor a
            list/tuple of obligations (fail closed).
    """
    if result is None:
        return
    items: Sequence[Any] = result if isinstance(result, list | tuple) else (result,)
    for item in items:
        if not isinstance(item, _OBLIGATIONS):
            raise ToolHookDenied(
                f"a pre-hook for tool '{tool_name}' returned an unsupported "
                f"value ({type(item).__name__}); refusing the call",
                rule="hook.invalid_return",
            )
    for item in items:
        if isinstance(item, RequireApproval):
            approvals.append(item)
        else:
            redactions.append(item)
