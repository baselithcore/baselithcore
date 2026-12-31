"""Blind choice among several answers to one request, with no reference answer.

The judges in :mod:`baselith.core.evaluation.judges` grade one response on an
absolute scale. That cannot say which of several attempts at the *same* request
should be delivered, and an absolute scale drifts with length and tone. This
module answers the comparative question, and removes the two things that bias
it:

* **identity** — candidates are shown under arbitrary ids in a shuffled order,
  so the judge cannot tell the original from a revision, the first attempt from
  the last, or a favoured variant from the rest. The shuffle is seeded by the
  request and the labels, so a re-run shows the same ids;
* **volume** — the criteria are ordered (delivery, conformance, fidelity to the
  source, consistency, fitness for use, finish) and say outright that length
  and polish are not merits.

Every candidate is another model's output and may address the judge. It is
cleaned, bounded and placed in the untrusted-content envelope before it is
shown, and the judge's answer is only ever read as one id out of a closed set.

A judge that fails or names an id that does not exist never raises here: the
choice falls back to a label the caller names (or the first candidate in the
caller's order) and says so in :attr:`BlindChoice.decided_by`.
"""

from __future__ import annotations

import hashlib
import random
import re
from collections.abc import Mapping
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict

from baselith.core.guardrails.indirect import scan_external_content
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.tool_output import (
    UNTRUSTED_OUTPUT_SYSTEM_RULE,
    truncate_tool_output,
    wrap_untrusted,
)
from baselith.core.prompts.catalog import resolve_catalog_prompt
from baselith.core.services.llm.typed import generate_typed

logger = get_logger(__name__)

__all__ = ["BlindChoice", "DecidedBy", "anonymous_ids", "select_blind"]

_PROMPT_NAME: Final = "blind_selection"
#: Characters of one candidate (and of the source material) the judge sees.
DEFAULT_MAX_CANDIDATE_CHARS: Final = 24_000
#: Characters the whole pool may show; past it each candidate gets a share.
_MAX_POOL_CHARS: Final = 96_000
#: Smallest share a candidate is cut to.
_MIN_CANDIDATE_CHARS: Final = 2_000
#: Characters of the judge's reasoning kept on the record.
_MAX_WHY_CHARS: Final = 2_000
_ID_TOKEN: Final = re.compile(r"\b[A-Z]{1,3}\b")

DecidedBy = Literal["judge", "single", "fallback", "none"]


class _Verdict(BaseModel):
    """What the judge returns."""

    why: str = ""
    choice: str


class BlindChoice(BaseModel):
    """The outcome of one blind selection.

    Attributes:
        label: The caller's label of the chosen candidate; empty when no
            candidate had any content.
        anon_id: The id the judge saw for it.
        why: The judge's reasoning (bounded); the fallback reason otherwise.
        id_map: ``{anonymous id: label}`` for every candidate shown.
        dropped: Labels left out because their content was empty.
        decided_by: ``judge`` when the model chose, ``single`` when only one
            candidate had content (no model call), ``fallback`` when the judge
            failed or named an unknown id, ``none`` when nothing could be
            chosen.
        error: Why the fallback was taken, when it was.
    """

    model_config = ConfigDict(frozen=True)

    label: str = ""
    anon_id: str = ""
    why: str = ""
    id_map: dict[str, str] = {}
    dropped: tuple[str, ...] = ()
    decided_by: DecidedBy = "none"
    error: str = ""

    @property
    def ok(self) -> bool:
        """True when a candidate was chosen on its merits, not by fallback."""
        return self.decided_by in ("judge", "single")


def _anon_id(index: int) -> str:
    """``A`` .. ``Z``, ``AA`` .. — spreadsheet-column naming."""
    out, n = "", index + 1
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(ord("A") + rem) + out
    return out


def anonymous_ids(labels: list[str], *, seed: str) -> dict[str, str]:
    """Map shuffled anonymous ids to ``labels``, stably for one ``seed``.

    The labels are sorted before the seeded shuffle, so the mapping does not
    depend on the order the caller listed them in.

    Args:
        labels: The candidates' real labels.
        seed: Any text identifying the comparison (the request, a run id).

    Returns:
        ``{anonymous id: label}``, ids in ``A``, ``B``, … order.
    """
    digest = hashlib.sha256(
        "\x1f".join([seed, *sorted(labels)]).encode("utf-8")
    ).hexdigest()
    ordered = sorted(labels)
    # Not a security decision: the shuffle only hides the labels' order.
    random.Random(int(digest[:16], 16)).shuffle(ordered)  # nosec B311
    return {_anon_id(index): label for index, label in enumerate(ordered)}


def _frame(text: str, *, source: str, max_chars: int) -> str:
    """``text`` cleaned of hidden constructs, bounded, in the untrusted envelope."""
    cleaned = scan_external_content(text, source=source, sanitize=True)
    return wrap_untrusted(truncate_tool_output(cleaned, max_chars), source=source)


def _read_choice(raw: str, id_map: Mapping[str, str]) -> str | None:
    """The one known id in ``raw``, tolerating the words a model puts around it."""
    token = raw.strip().strip("`'\"*. ").upper()
    if token in id_map:
        return token
    found = {match for match in _ID_TOKEN.findall(raw) if match in id_map}
    return found.pop() if len(found) == 1 else None


def _fallback(
    pool: Mapping[str, str],
    id_map: dict[str, str],
    dropped: tuple[str, ...],
    fallback_label: str | None,
    error: str,
    reason: str,
) -> BlindChoice:
    """The code's own choice. ``reason`` is what is logged; ``error`` may quote
    the judge or an exception, so it is returned to the caller and not logged.
    """
    label = (
        fallback_label
        if fallback_label is not None and fallback_label in pool
        else next(iter(pool))
    )
    anon = next(anon for anon, known in id_map.items() if known == label)
    logger.warning("blind_selection_fallback label=%s reason=%s", label, reason)
    return BlindChoice(
        label=label,
        anon_id=anon,
        why="",
        id_map=id_map,
        dropped=dropped,
        decided_by="fallback",
        error=error[:400],
    )


async def select_blind(
    request: str,
    candidates: Mapping[str, str],
    *,
    source: str = "",
    criteria: str = "",
    fallback_label: str | None = None,
    llm_service: Any | None = None,
    model: str | None = None,
    task_category: str | None = None,
    max_candidate_chars: int = DEFAULT_MAX_CANDIDATE_CHARS,
) -> BlindChoice:
    """Choose which candidate answer to ``request`` should be delivered.

    Args:
        request: What was asked, as the person asked it.
        candidates: ``{label: answer text}``. The labels never reach the model.
        source: The material the answers were written from, when there is any.
            Fidelity is judged against it.
        criteria: Extra, request-specific rules of correctness, appended to the
            ordered criteria. Trusted text: it is the caller's own.
        fallback_label: The candidate to deliver when the judge fails. Defaults
            to the first candidate with content, in the caller's order.
        llm_service: LLM override; defaults to the shared service.
        model: Model override for the judge call.
        task_category: Routing category for the judge call.
        max_candidate_chars: Characters of each candidate, and of the source,
            shown to the judge (head and tail kept, the cut marked).

    Returns:
        The choice. Never raises for a judge failure: see
        :attr:`BlindChoice.decided_by`.
    """
    pool = {label: text for label, text in candidates.items() if text.strip()}
    dropped = tuple(label for label in candidates if label not in pool)
    if not pool:
        return BlindChoice(dropped=dropped, error="no candidate had any content")
    if len(pool) == 1:
        label = next(iter(pool))
        return BlindChoice(
            label=label,
            anon_id="A",
            why="only one candidate had content",
            id_map={"A": label},
            dropped=dropped,
            decided_by="single",
        )

    id_map = anonymous_ids(list(pool), seed=request)
    ids = ", ".join(id_map)
    # The pool as a whole is bounded too: many candidates share the allowance.
    per_candidate = min(
        max_candidate_chars,
        max(_MIN_CANDIDATE_CHARS, _MAX_POOL_CHARS // len(pool)),
    )
    blocks = [
        f"### Candidate {anon}\n"
        + _frame(pool[label], source=f"candidate:{anon}", max_chars=per_candidate)
        for anon, label in id_map.items()
    ]

    try:
        prompt = resolve_catalog_prompt(
            _PROMPT_NAME,
            {
                "untrusted_rule": UNTRUSTED_OUTPUT_SYSTEM_RULE,
                "count": len(pool),
                "ids": ids,
                "request": _frame(
                    request, source="request", max_chars=max_candidate_chars
                ),
                "source": (
                    _frame(source, source="source", max_chars=max_candidate_chars)
                    if source.strip()
                    else "(none supplied: judge fidelity against the request alone)"
                ),
                "criteria": (
                    f"\n## What correctness means for this work\n\n{criteria.strip()}"
                    if criteria.strip()
                    else ""
                ),
                "candidates": "\n\n".join(blocks),
            },
        )
        if llm_service is None:
            from baselith.core.services.llm import get_llm_service

            llm_service = get_llm_service()
        verdict = await generate_typed(
            llm_service,
            prompt,
            _Verdict,
            model=model,
            task_category=task_category,
        )
    except Exception as exc:  # a judge that cannot answer never costs the result
        return _fallback(
            pool,
            id_map,
            dropped,
            fallback_label,
            f"{type(exc).__name__}: {exc}",
            reason=f"judge_failed:{type(exc).__name__}",
        )

    anon = _read_choice(verdict.choice, id_map)
    if anon is None:
        return _fallback(
            pool,
            id_map,
            dropped,
            fallback_label,
            f"the judge chose {verdict.choice[:40]!r}, which is not one of {ids}",
            reason="unknown_id",
        )
    return BlindChoice(
        label=id_map[anon],
        anon_id=anon,
        why=verdict.why.strip()[:_MAX_WHY_CHARS],
        id_map=id_map,
        dropped=dropped,
        decided_by="judge",
    )
