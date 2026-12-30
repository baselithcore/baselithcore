"""What a bundle may contain, enforced by code before anything runs it.

A proposer is asked to stay on the surface, to keep standing text small and to
write nothing aimed at whoever reads the bundle next. This module checks each
of those on the result: the prompt requests, the code enforces. The problems it
returns are written to be fed back verbatim as the reason of a rejection, so
every one names the component and what to do about it — and never quotes the
offending text, because that text is exactly what must not be repeated to a
model as if it were an instruction.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Final

from baselith.core.guardrails.indirect import IndirectInjectionScanner
from baselith.core.guardrails.markup_scan import html_comment_bodies
from baselith.core.observability.logging import get_logger
from baselith.core.optimization.refinement.rendering import name_for_prompt
from baselith.core.optimization.refinement.types import (
    Bundle,
    ProposedEdit,
    Surface,
)

logger = get_logger(__name__)

__all__ = [
    "ExtraCheck",
    "apply_edits",
    "bundle_problems",
    "changed_components",
    "overlap",
]

_SCANNER: Final = IndirectInjectionScanner()

#: A caller's own invariants: ``bundle -> problems`` (empty when it is valid).
ExtraCheck = Callable[[Mapping[str, str]], Sequence[str]]


def apply_edits(parent: Mapping[str, str], edits: Sequence[ProposedEdit]) -> Bundle:
    """Return ``parent`` with ``edits`` applied; untouched components are inherited.

    A ``set`` whose text is blank is a deletion: an empty component is a
    component that does not exist.
    """
    bundle = dict(parent)
    for edit in edits:
        name = edit.component.strip()
        if edit.action == "delete" or not edit.text.strip():
            bundle.pop(name, None)
        else:
            bundle[name] = edit.text
    return bundle


def changed_components(
    before: Mapping[str, str], after: Mapping[str, str]
) -> tuple[str, ...]:
    """Names added, removed or modified between two bundles, sorted."""
    names = set(before) | set(after)
    return tuple(sorted(name for name in names if before.get(name) != after.get(name)))


def _vetting_problem(name: str, text: str) -> str | None:
    """Why model-written component text may not be adopted, or ``None``."""
    if html_comment_bodies(text):
        return f"`{name}` carries an HTML comment; write plain text only"
    result = _SCANNER.scan(text)
    if result.is_suspicious:
        kinds = ", ".join(sorted(kind.value for kind in result.kinds()))
        return (
            f"`{name}` was flagged as text that addresses or conceals something "
            f"from its reader ({kinds}); state the rule plainly, without hidden "
            "characters, links or instructions about what to tell the user"
        )
    return None


def bundle_problems(
    surface: Surface,
    bundle: Mapping[str, str],
    parent: Mapping[str, str],
    *,
    extra_check: ExtraCheck | None = None,
    origin: Mapping[str, str] | None = None,
) -> list[str]:
    """Every reason ``bundle`` may not replace ``parent``; empty when it may.

    Size and surface rules apply to the whole bundle. The content scan applies
    only to the components that differ from ``parent`` and from ``origin``:
    text the operator wrote is not second-guessed here, whether it is still
    in place or is being put back.

    A problem never quotes a name that is not a plain identifier, and never
    quotes component text: both are model-written, and a problem is read by
    the next request.

    Args:
        surface: The editable surface.
        bundle: The candidate bundle.
        parent: The bundle it was edited from.
        extra_check: The caller's own invariants, run last. One that raises
            is reported as a problem; it does not abort the refinement.
        origin: The bundle the refinement started from, when ``parent`` is a
            later checkpoint.

    Returns:
        Actionable problems, one sentence each.
    """
    problems: list[str] = []
    off_surface = sorted(name for name in bundle if not surface.allows(name))
    if off_surface:
        allowed = ", ".join(f"`{name}`" for name in surface.always_on)
        prefixes = ", ".join(f"`{p}<name>`" for p in surface.on_demand_prefixes)
        problems.append(
            "these components are not on the editable surface: "
            + ", ".join(name_for_prompt(name) for name in off_surface[:6])
            + f"; use only {allowed}"
            + (f" or {prefixes}" if prefixes else "")
        )
    if len(bundle) > surface.max_components:
        problems.append(
            f"the configuration has {len(bundle)} components, over the "
            f"{surface.max_components} allowed; remove some"
        )
    if not surface.always_on_text(bundle).strip():
        problems.append(
            "no always-in-context component has any text; a configuration with "
            "no standing instruction does not exist — trim it, never empty it"
        )
    standing = len(surface.always_on_text(bundle))
    if standing > surface.always_on_max_chars:
        problems.append(
            f"the always-in-context text is {standing} characters, over the "
            f"{surface.always_on_max_chars} cap; cut something to pay for what "
            "you added, or move it to an on-demand component"
        )
    for name in sorted(bundle):
        if len(bundle[name]) > surface.max_component_chars:
            problems.append(
                f"{name_for_prompt(name)} is {len(bundle[name])} characters, "
                f"over the {surface.max_component_chars} cap for one component"
            )
    restored = origin or {}
    for name in changed_components(parent, bundle):
        if name not in bundle or not surface.allows(name):
            continue
        if restored.get(name) == bundle[name]:
            continue
        problem = _vetting_problem(name, bundle[name])
        if problem:
            problems.append(problem)
    if extra_check is not None:
        try:
            problems.extend(str(problem) for problem in extra_check(bundle))
        except Exception as exc:  # caller code: a broken check rejects, never aborts
            logger.warning(
                "refinement_extra_check_failed error_type=%s", type(exc).__name__
            )
            problems.append(
                "the caller's own check could not be run on this configuration"
            )
    return problems


def _lines(bundle: Mapping[str, str]) -> set[str]:
    return {
        f"{name}\x1f{line.strip()}"
        for name, text in bundle.items()
        for line in text.splitlines()
        if line.strip()
    }


def overlap(bundles: Sequence[Mapping[str, str]]) -> float:
    """Mean pairwise line overlap (Jaccard) of ``bundles``, in ``[0, 1]``.

    ``1.0`` means the bundles are the same text: independent composers that
    all land on one body explored nothing, and more of them buys nothing.
    Fewer than two bundles is ``1.0`` by definition.
    """
    if len(bundles) < 2:
        return 1.0
    sets = [_lines(bundle) for bundle in bundles]
    overlaps: list[float] = []
    for index, first in enumerate(sets):
        for second in sets[index + 1 :]:
            union = first | second
            overlaps.append(len(first & second) / len(union) if union else 1.0)
    return round(sum(overlaps) / len(overlaps), 4)
