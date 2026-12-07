"""Stability-tier import ratchet: no package may lean on a less stable one.

``baselith/core/stability.py`` classifies every package as ``stable``, ``beta``,
``experimental`` or ``deprecated``, and the tier is a promise about what it
costs to change that package. A ``stable`` package that imports an
``experimental`` one inherits the weaker promise: the day the experiment is
reshaped, the stable code breaks, and the removal policy that was supposed to
protect it never applied. Packages drifted into that state quietly; this gate
stops it getting worse.

It measures, with ``ast`` and no import of the tree, every pair of packages where
the importer sits on a more stable tier than the imported one, and the strongest
kind of import between them:

* ``eager``  — at module level: loading the importer loads the other package;
* ``lazy``   — inside a function: only when that code runs;
* ``typing`` — under ``if TYPE_CHECKING``: no runtime dependency at all.

``scripts/stability_tier_baseline.json`` freezes the pairs that exist. The gate
fails on a pair that is not recorded, on a recorded pair whose import got
stronger (a ``typing`` import that became ``lazy`` or ``eager``), and on a
recorded pair that has gone or weakened until the baseline is refreshed, so it
only ever moves toward fewer and weaker inversions. Fix a failure by inverting
the dependency (a protocol in the more stable package, or a lazy import behind
the call that needs it), or by promoting the imported package, which is a
separate and deliberate decision recorded in ``stability.py``.

Usage:
    python scripts/check_stability_tiers.py                    # gate
    python scripts/check_stability_tiers.py --update-baseline  # record reductions
    python scripts/check_stability_tiers.py --init-baseline    # first baseline only
    python scripts/check_stability_tiers.py --list             # every inversion
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections.abc import Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from baselith.core.stability import PACKAGE_STABILITY, Stability  # noqa: E402

BASELINE_PATH = Path(__file__).resolve().parent / "stability_tier_baseline.json"

#: Position on the ladder: a higher number is a weaker promise.
_RANK: dict[Stability, int] = {
    Stability.STABLE: 0,
    Stability.BETA: 1,
    Stability.EXPERIMENTAL: 2,
    Stability.DEPRECATED: 3,
}
#: How binding an import is: a higher number loads the other package sooner.
_KIND_RANK: dict[str, int] = {"typing": 0, "lazy": 1, "eager": 2}

Pair = tuple[str, str]


def _package_of(dotted: str) -> str | None:
    """``baselith.core.<package>`` for a module path inside core, else ``None``."""
    parts = dotted.split(".")
    if ".".join(parts[:2]) != "baselith.core" or len(parts) < 3:
        return None
    return ".".join(parts[:3])


def _resolve_relative(
    module: str, is_package: bool, level: int, name: str | None
) -> str:
    base = module.split(".")
    if not is_package:
        base = base[:-1]
    if level > 1:
        base = base[: len(base) - (level - 1)]
    return ".".join([*base, *([name] if name else [])])


class _ImportCollector(ast.NodeVisitor):
    """Every import of a module with its kind: eager, lazy or typing."""

    def __init__(self, module: str, is_package: bool) -> None:
        self._module = module
        self._is_package = is_package
        self._function_depth = 0
        self._typing_depth = 0
        self.found: list[tuple[str, str]] = []

    def _kind(self) -> str:
        if self._typing_depth:
            return "typing"
        return "lazy" if self._function_depth else "eager"

    def _visit_function(self, node: ast.AST) -> None:
        self._function_depth += 1
        self.generic_visit(node)
        self._function_depth -= 1

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function
    visit_Lambda = _visit_function

    def visit_If(self, node: ast.If) -> None:
        if "TYPE_CHECKING" not in ast.unparse(node.test):
            self.generic_visit(node)
            return
        self._typing_depth += 1
        for child in node.body:
            self.visit(child)
        self._typing_depth -= 1
        for child in node.orelse:
            self.visit(child)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.found.append((alias.name, self._kind()))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level:
            target = _resolve_relative(
                self._module, self._is_package, node.level, node.module
            )
        else:
            target = node.module or ""
        if target == "baselith.core":
            for alias in node.names:
                self.found.append((f"baselith.core.{alias.name}", self._kind()))
        elif target:
            self.found.append((target, self._kind()))


def _module_name(root: Path, path: Path) -> str:
    parts = list(path.relative_to(root).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def collect_inversions(
    root: Path, *, tiers: Mapping[str, Stability] = PACKAGE_STABILITY
) -> dict[Pair, str]:
    """Every ``(importer package, imported package)`` pair that inverts the tiers.

    Returns:
        ``{(importer, imported): strongest kind}``. Modules that sit directly
        in ``baselith/core/`` (``context``, ``exceptions``, ...) belong to no
        package and neither import nor are imported as one.
    """
    core = root / "baselith" / "core"
    found: dict[Pair, str] = {}
    for path in sorted(core.rglob("*.py")):
        if "__pycache__" in path.parts or path.parent == core:
            continue
        source_pkg = _package_of(_module_name(root, path))
        if source_pkg is None or source_pkg not in tiers:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError:
            continue
        collector = _ImportCollector(
            _module_name(root, path), path.name == "__init__.py"
        )
        collector.visit(tree)
        for target, kind in collector.found:
            target_pkg = _package_of(target)
            if (
                target_pkg is None
                or target_pkg == source_pkg
                or target_pkg not in tiers
            ):
                continue
            if _RANK[tiers[target_pkg]] <= _RANK[tiers[source_pkg]]:
                continue
            pair = (source_pkg, target_pkg)
            previous = found.get(pair)
            if previous is None or _KIND_RANK[kind] > _KIND_RANK[previous]:
                found[pair] = kind
    return found


def load_baseline(path: Path) -> dict[Pair, str]:
    """The recorded inversions, ``{}`` when no baseline exists."""
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    pairs: dict[Pair, str] = {}
    for key, kind in payload.get("pairs", {}).items():
        importer, _, imported = key.partition(" -> ")
        pairs[(importer, imported)] = str(kind)
    return pairs


def write_baseline(path: Path, pairs: Mapping[Pair, str]) -> None:
    payload = {
        "_comment": (
            "Package pairs where the importer sits on a more stable tier than the "
            "imported package, with the strongest import kind between them "
            "(typing < lazy < eager). A ratchet: a new or stronger pair fails the "
            "gate, a reduction is recorded with --update-baseline. See "
            "scripts/check_stability_tiers.py."
        ),
        "pairs": {
            f"{importer} -> {imported}": kind
            for (importer, imported), kind in sorted(pairs.items())
        },
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _label(pair: Pair, tiers: Mapping[str, Stability]) -> str:
    return f"{pair[0]} [{tiers[pair[0]]}] -> {pair[1]} [{tiers[pair[1]]}]"


def check_tiers(
    root: Path,
    *,
    baseline: Mapping[Pair, str],
    tiers: Mapping[str, Stability] = PACKAGE_STABILITY,
) -> list[str]:
    """Human-readable violations: new pairs, stronger pairs, and stale entries."""
    current = collect_inversions(root, tiers=tiers)
    violations: list[str] = []
    for pair, kind in sorted(current.items()):
        recorded = baseline.get(pair)
        if recorded is None:
            violations.append(
                f"new inversion: {_label(pair, tiers)} ({kind} import) — invert the "
                "dependency, or promote the imported package on purpose"
            )
        elif _KIND_RANK[kind] > _KIND_RANK[recorded]:
            violations.append(
                f"stronger inversion: {_label(pair, tiers)} is now a {kind} import, "
                f"recorded as {recorded} — keep it as it was"
            )
    for pair, recorded in sorted(baseline.items()):
        now = current.get(pair)
        if now is None:
            violations.append(
                f"stale baseline entry: {pair[0]} -> {pair[1]} no longer inverts the "
                "tiers — run --update-baseline"
            )
        elif _KIND_RANK[now] < _KIND_RANK[recorded]:
            violations.append(
                f"stale baseline entry: {pair[0]} -> {pair[1]} is now {now}, recorded "
                f"as {recorded} (weaker) — run --update-baseline"
            )
    return violations


def reduce_baseline(
    current: Mapping[Pair, str], baseline: Mapping[Pair, str]
) -> tuple[dict[Pair, str], list[Pair]]:
    """The baseline after recording reductions, and the pairs that cannot be.

    A pair that is new, or stronger than recorded, is returned in the second
    list and left out: the tool never makes an inversion easier to add.
    """
    reduced: dict[Pair, str] = {}
    refused: list[Pair] = []
    for pair, kind in current.items():
        recorded = baseline.get(pair)
        if recorded is None or _KIND_RANK[kind] > _KIND_RANK[recorded]:
            refused.append(pair)
        else:
            reduced[pair] = kind
    return reduced, refused


def main(
    argv: list[str] | None = None,
    *,
    root: Path = REPO_ROOT,
    baseline_path: Path = BASELINE_PATH,
    tiers: Mapping[str, Stability] = PACKAGE_STABILITY,
) -> int:
    """CLI entrypoint."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update-baseline", action="store_true")
    parser.add_argument("--init-baseline", action="store_true")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args(argv)

    current = collect_inversions(root, tiers=tiers)
    if args.list:
        for pair, kind in sorted(current.items()):
            print(f"{kind:7} {_label(pair, tiers)}")
        return 0
    if args.init_baseline:
        if baseline_path.exists():
            print("baseline already exists; use --update-baseline", file=sys.stderr)
            return 1
        write_baseline(baseline_path, current)
        print(f"Baseline written: {len(current)} inversion(s) recorded.")
        return 0

    baseline = load_baseline(baseline_path)
    if args.update_baseline:
        reduced, refused = reduce_baseline(current, baseline)
        if refused:
            print(
                "These inversions are new or stronger than recorded and have to be "
                "added by hand, in a diff a reviewer reads, or fixed:",
                file=sys.stderr,
            )
            for pair in sorted(refused):
                print(f" - {_label(pair, tiers)}", file=sys.stderr)
            return 1
        write_baseline(baseline_path, reduced)
        print(f"Baseline refreshed: {len(reduced)} inversion(s) recorded.")
        return 0

    violations = check_tiers(root, baseline=baseline, tiers=tiers)
    if violations:
        print("Stability-tier import drift:", file=sys.stderr)
        for violation in violations:
            print(f" - {violation}", file=sys.stderr)
        return 1
    print(
        f"Stability tiers OK ({len(current)} recorded inversion(s), none new or "
        "stronger)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
