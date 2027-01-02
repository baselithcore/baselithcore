#!/usr/bin/env python3
"""Mutation-survivor ratchet for the security modules.

A surviving mutant is a change to security code that no test notices. The
nightly job mutates the modules named in ``[tool.mutmut]`` (``pyproject.toml``);
this script reads what ``mutmut`` reported and compares the survivors of each
module with ``scripts/mutation_survivors_baseline.json``. The number may only
go down.

What is frozen there is not a debt to work through: those mutants either change
nothing observable or only reword a prompt, a log line or an error text. A count
above the baseline is a new hole, and the fix is the test that kills it.

A run that stopped half way, or that never reached a module, fails too: it has
few survivors only because it has few results.

Usage:
    mutmut run && mutmut results --all true > results.txt
    python scripts/check_mutation_survivors.py results.txt
    python scripts/check_mutation_survivors.py results.txt --update-baseline
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

BASELINE_PATH = Path(__file__).resolve().parent / "mutation_survivors_baseline.json"

_RESULT_LINE = re.compile(r"^\s+(?P<module>[\w.]+)\.\S+__mutmut_\d+: (?P<status>.+)$")

#: Statuses of a mutant some test reacted to.
_NOTICED = frozenset({"killed", "timeout", "caught by type check"})
#: Statuses of a mutant that got no verdict at all.
_UNFINISHED = frozenset({"not checked", "check was interrupted by user"})


def read_results(text: str) -> dict[str, Counter[str]]:
    """Count the mutants of each module by outcome.

    Args:
        text: The output of ``mutmut results --all true``.

    Returns:
        Per module, how many were ``noticed``, ``survived`` and ``unfinished``.
        Anything that is not clearly noticed counts as survived: a mutant no
        test reaches, or one that crashed the runner, was not caught.
    """
    outcomes: dict[str, Counter[str]] = {}
    for line in text.splitlines():
        match = _RESULT_LINE.match(line)
        if match is None:
            continue
        status = match["status"].strip()
        if status in _NOTICED:
            outcome = "noticed"
        elif status in _UNFINISHED:
            outcome = "unfinished"
        else:
            outcome = "survived"
        outcomes.setdefault(match["module"], Counter())[outcome] += 1
    return outcomes


def check(outcomes: dict[str, Counter[str]], baseline: dict[str, int]) -> list[str]:
    """Compare one run with the frozen counts and return the violations."""
    problems = []
    for module in sorted(baseline.keys() | outcomes.keys()):
        counts = outcomes.get(module, Counter())
        if not counts["noticed"]:
            problems.append(
                f"{module}: no mutant was caught, so the run did not test it "
                "(or the results lack --all true)"
            )
        if counts["unfinished"]:
            problems.append(
                f"{module}: {counts['unfinished']} mutant(s) without a verdict; "
                "the run is incomplete"
            )
        allowed = baseline.get(module, 0)
        if counts["survived"] > allowed:
            problems.append(
                f"{module}: {counts['survived']} surviving mutant(s), at most "
                f"{allowed} allowed; add the test that kills the new one "
                "(`mutmut show <name>`)"
            )
    return problems


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("results", type=Path, help="output of `mutmut results`")
    parser.add_argument("--baseline", type=Path, default=BASELINE_PATH)
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="lower the frozen counts to this run's; never raises one",
    )
    args = parser.parse_args(argv)

    payload = json.loads(args.baseline.read_text(encoding="utf-8"))
    baseline = {str(k): int(v) for k, v in payload["modules"].items()}
    outcomes = read_results(args.results.read_text(encoding="utf-8"))

    problems = check(outcomes, baseline)
    if problems:
        print("Mutation survivors:", *problems, sep="\n  ", file=sys.stderr)
        return 1

    current = {module: outcomes[module]["survived"] for module in baseline}
    if current == baseline:
        print(f"Mutation survivors: {sum(current.values())}, as frozen.")
    elif args.update_baseline:
        payload["modules"] = current
        text = json.dumps(payload, indent=2, ensure_ascii=False)
        args.baseline.write_text(text + "\n", encoding="utf-8")
        print(f"Baseline lowered to {sum(current.values())} survivor(s).")
    else:
        print(
            f"Mutation survivors: {sum(current.values())}, below the "
            f"{sum(baseline.values())} frozen. Run again with --update-baseline."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
