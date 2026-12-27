"""How bundles, runs and candidates are shown to a model.

Everything a stage reads besides its own instructions is text some model or
tool produced: a run's output, its trajectory, a component an earlier author
wrote. It is shown as data — cleaned of hidden constructs, bounded, and inside
the untrusted-content envelope — and a name is only ever printed when it is a
plain identifier, because a name is model-written too.

A section holds a fixed allowance however many items it lists: past
:data:`FULL_ALLOWANCE_ITEMS` items, each one gets a smaller share, so a wide
or deep refinement cannot grow a prompt without bound.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Final

from baselith.core.guardrails.indirect import scan_external_content
from baselith.core.optimization.refinement.types import Probe, Stage, Surface
from baselith.core.orchestration.tool_output import (
    truncate_tool_output,
    wrap_untrusted,
)

__all__ = [
    "FULL_ALLOWANCE_ITEMS",
    "Evidence",
    "frame",
    "item_allowance",
    "name_for_prompt",
    "render_bundle",
    "render_candidates",
    "render_probes",
    "render_surface",
]

#: One finished stage and the run of its bundle (``None`` when it was not run).
Evidence = tuple[Stage, Probe | None]

#: Items a section shows at the full per-item allowance.
FULL_ALLOWANCE_ITEMS: Final = 4
#: Smallest share an item is cut to: below this a run can no longer be read.
_MIN_ITEM_CHARS: Final = 1_000
#: A name that can be printed outside the envelope.
_PLAIN_NAME: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-/]{0,79}")


def name_for_prompt(name: str) -> str:
    """``name`` in backticks when it is a plain identifier, else a placeholder.

    Component and source names come back from a model. One that is not a plain
    identifier is never echoed: quoting it would put its text, unframed, into
    the next prompt.
    """
    cleaned = name.strip()
    if _PLAIN_NAME.fullmatch(cleaned):
        return f"`{cleaned}`"
    return "(a name that is not a plain identifier)"


def item_allowance(max_chars: int, items: int) -> int:
    """Characters each of ``items`` may show so the section stays bounded."""
    if items <= FULL_ALLOWANCE_ITEMS:
        return max_chars
    return max(_MIN_ITEM_CHARS, max_chars * FULL_ALLOWANCE_ITEMS // items)


def frame(text: str, *, source: str, max_chars: int) -> str:
    """``text`` cleaned of hidden constructs, bounded, in the untrusted envelope."""
    cleaned = scan_external_content(text, source=source, sanitize=True)
    return wrap_untrusted(truncate_tool_output(cleaned, max_chars), source=source)


def render_surface(surface: Surface) -> str:
    """The component names that exist, and what each costs at run time."""
    rows = ["| component | when it is in context |", "|---|---|"]
    rows += [f"| `{name}` | always, on every run |" for name in surface.always_on]
    rows += [
        f"| `{prefix}<name>` | on demand, only when it is used |"
        for prefix in surface.on_demand_prefixes
    ]
    rows.append(
        f"\nThe always-in-context components may hold "
        f"{surface.always_on_max_chars} characters together, and any one "
        f"component {surface.max_component_chars}. No other component name exists."
    )
    return "\n".join(rows)


def render_bundle(
    surface: Surface, bundle: Mapping[str, str], *, source: str, max_chars: int
) -> str:
    """Every component of ``bundle``, with its cost class and size."""
    if not bundle:
        return "(no component)"
    limit = item_allowance(max_chars, len(bundle))
    blocks = []
    for index, name in enumerate(sorted(bundle), start=1):
        where = "always in context" if name in surface.always_on else "on demand"
        blocks.append(
            f"### {name_for_prompt(name)} ({where}, {len(bundle[name])} characters)\n"
            + frame(bundle[name], source=f"{source}:{index}", max_chars=limit)
        )
    return "\n\n".join(blocks)


def _render_probe(probe: Probe, *, max_chars: int) -> str:
    status = "delivered a result" if probe.delivered else "DELIVERED NOTHING"
    parts = [f"Run `{probe.label}`: {status}."]
    if probe.error:
        parts.append(
            "It ended with an error:\n"
            + frame(probe.error, source=f"error:{probe.label}", max_chars=max_chars)
        )
    if probe.output.strip():
        parts.append(
            "What it delivered:\n"
            + frame(probe.output, source=f"result:{probe.label}", max_chars=max_chars)
        )
    parts.append(
        "What it did on the way:\n"
        + (
            frame(probe.trajectory, source=f"run:{probe.label}", max_chars=max_chars)
            if probe.trajectory.strip()
            else "(nothing was recorded)"
        )
    )
    return "\n".join(parts)


def render_probes(probes: Sequence[Probe], *, max_chars: int) -> str:
    """The runs of one bundle, one block each."""
    if not probes:
        return "(it was not run)"
    limit = item_allowance(max_chars, len(probes))
    return "\n\n".join(_render_probe(probe, max_chars=limit) for probe in probes)


def render_candidates(pool: Sequence[Evidence], *, max_chars: int) -> str:
    """Each candidate: what it changed, why its author says so, and how it ran."""
    if not pool:
        return "(none)"
    limit = item_allowance(max_chars, len(pool))
    blocks = []
    for stage, probe in pool:
        kind = "composition" if stage.kind == "compose" else f"{stage.kind} lens"
        lines = [
            f"### Candidate `{stage.label}` ({kind}), edited from `{stage.parent}`"
        ]
        if stage.fell_back:
            lines.append(f"Its author gave no valid edit: it equals `{stage.parent}`.")
        elif not stage.changed:
            lines.append(f"Its author proposed no change: it equals `{stage.parent}`.")
        else:
            for index, name in enumerate(stage.changed, start=1):
                shown = name_for_prompt(name)
                if name in stage.bundle:
                    lines.append(
                        f"It set {shown} to:\n"
                        + frame(
                            stage.bundle[name],
                            source=f"candidate:{stage.label}:{index}",
                            max_chars=limit,
                        )
                    )
                else:
                    lines.append(f"It removed {shown}.")
            if stage.notes:
                lines.append(
                    "Its author's reasons:\n"
                    + frame(
                        "\n".join(f"- {note}" for note in stage.notes),
                        source=f"reasons:{stage.label}",
                        max_chars=limit,
                    )
                )
            lines.append(
                _render_probe(probe, max_chars=limit)
                if probe is not None
                else "(it was not run)"
            )
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)
