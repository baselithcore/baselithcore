"""Tests for the stability-tier import ratchet (scripts/check_stability_tiers.py)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from baselith.core.stability import PACKAGE_STABILITY, Stability
from scripts.check_stability_tiers import (
    BASELINE_PATH,
    REPO_ROOT,
    check_tiers,
    collect_inversions,
    load_baseline,
    main,
    reduce_baseline,
)

TIERS = {
    "baselith.core.stable_a": Stability.STABLE,
    "baselith.core.beta_b": Stability.BETA,
    "baselith.core.exp_c": Stability.EXPERIMENTAL,
    "baselith.core.old_d": Stability.DEPRECATED,
}
A, B, C, D = (f"baselith.core.{n}" for n in ("stable_a", "beta_b", "exp_c", "old_d"))


def _module(root: Path, dotted: str, body: str) -> None:
    path = root.joinpath(*dotted.split(".")).with_suffix(".py")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _tree(root: Path, **modules: str) -> Path:
    for pkg in ("stable_a", "beta_b", "exp_c", "old_d"):
        _module(root, f"baselith.core.{pkg}.__init__", "")
    for dotted, body in modules.items():
        _module(root, dotted.replace("__", "."), body)
    return root


def _collect(root: Path):
    return collect_inversions(root, tiers=TIERS)


def test_a_more_stable_package_importing_a_less_stable_one_is_an_inversion(tmp_path):
    root = _tree(
        tmp_path,
        **{"baselith__core__stable_a__x": "from baselith.core.beta_b import y\n"},
    )

    assert _collect(root) == {(A, B): "eager"}


def test_importing_a_more_stable_or_equal_tier_is_not_an_inversion(tmp_path):
    root = _tree(
        tmp_path,
        **{
            "baselith__core__beta_b__x": "from baselith.core.stable_a import y\n",
            "baselith__core__beta_b__y": "import baselith.core.beta_b.x\n",
            "baselith__core__old_d__z": "from baselith.core.exp_c import q\n",
        },
    )

    assert _collect(root) == {}


def test_the_kind_is_eager_lazy_or_typing(tmp_path):
    root = _tree(
        tmp_path,
        **{
            "baselith__core__stable_a__eager": "from baselith.core.exp_c import a\n",
            "baselith__core__beta_b__lazy": (
                "def f():\n    from baselith.core.exp_c import a\n"
            ),
            "baselith__core__stable_a__typed": (
                "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n    from baselith.core.beta_b import a\n"
            ),
        },
    )

    assert _collect(root) == {
        (A, C): "eager",
        (B, C): "lazy",
        (A, B): "typing",
    }


def test_the_strongest_kind_between_two_packages_wins(tmp_path):
    root = _tree(
        tmp_path,
        **{
            "baselith__core__stable_a__one": (
                "def f():\n    from baselith.core.beta_b import a\n"
            ),
            "baselith__core__stable_a__two": "import baselith.core.beta_b\n",
        },
    )

    assert _collect(root) == {(A, B): "eager"}


def test_the_else_branch_of_type_checking_is_runtime(tmp_path):
    root = _tree(
        tmp_path,
        **{
            "baselith__core__stable_a__x": (
                "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n    pass\nelse:\n"
                "    from baselith.core.beta_b import a\n"
            )
        },
    )

    assert _collect(root) == {(A, B): "eager"}


def test_relative_imports_are_resolved(tmp_path):
    root = _tree(
        tmp_path,
        **{"baselith__core__stable_a__sub__x": "from ...beta_b.z import w\n"},
    )
    _module(root, "baselith.core.stable_a.sub.__init__", "")

    assert _collect(root) == {(A, B): "eager"}


def test_from_core_import_package_counts_as_the_package(tmp_path):
    root = _tree(
        tmp_path,
        **{"baselith__core__stable_a__x": "from baselith.core import beta_b\n"},
    )

    assert _collect(root) == {(A, B): "eager"}


def test_a_deprecated_target_is_the_least_stable(tmp_path):
    root = _tree(
        tmp_path,
        **{"baselith__core__stable_a__x": "from baselith.core.old_d import q\n"},
    )

    assert _collect(root) == {(A, D): "eager"}


def test_modules_outside_a_classified_package_are_ignored(tmp_path):
    root = _tree(
        tmp_path,
        **{
            "baselith__core__context": "from baselith.core.exp_c import a\n",
            "baselith__core__stable_a__x": "from baselith.core.context import g\n",
        },
    )

    assert _collect(root) == {}


def test_a_new_pair_fails(tmp_path):
    root = _tree(
        tmp_path,
        **{"baselith__core__stable_a__x": "from baselith.core.exp_c import a\n"},
    )

    violations = check_tiers(root, baseline={}, tiers=TIERS)

    assert len(violations) == 1
    assert "stable_a" in violations[0] and "exp_c" in violations[0]
    assert "new" in violations[0]


def test_a_lazy_pair_that_gains_an_eager_import_fails(tmp_path):
    root = _tree(
        tmp_path,
        **{"baselith__core__stable_a__x": "from baselith.core.exp_c import a\n"},
    )

    violations = check_tiers(root, baseline={(A, C): "lazy"}, tiers=TIERS)

    assert len(violations) == 1 and "eager" in violations[0] and "lazy" in violations[0]


def test_a_recorded_pair_passes(tmp_path):
    root = _tree(
        tmp_path,
        **{"baselith__core__stable_a__x": "from baselith.core.exp_c import a\n"},
    )

    assert check_tiers(root, baseline={(A, C): "eager"}, tiers=TIERS) == []


def test_a_stale_entry_fails_until_the_baseline_is_refreshed(tmp_path):
    root = _tree(tmp_path)

    gone = check_tiers(root, baseline={(A, C): "eager"}, tiers=TIERS)
    assert len(gone) == 1 and "no longer" in gone[0]

    root = _tree(
        tmp_path / "w",
        **{
            "baselith__core__stable_a__x": (
                "def f():\n    from baselith.core.exp_c import a\n"
            )
        },
    )
    weaker = check_tiers(root, baseline={(A, C): "eager"}, tiers=TIERS)
    assert len(weaker) == 1 and "weaker" in weaker[0]


def test_reducing_never_adds_or_strengthens(tmp_path):
    current = {(A, C): "lazy", (A, B): "eager"}
    baseline = {(A, C): "eager", (B, C): "lazy"}

    reduced, refused = reduce_baseline(current, baseline)

    assert reduced == {(A, C): "lazy"}
    assert sorted(refused) == [(A, B)]


def test_main_update_baseline_refuses_to_record_a_new_pair(tmp_path, capsys):
    root = _tree(
        tmp_path,
        **{"baselith__core__stable_a__x": "from baselith.core.exp_c import a\n"},
    )
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"pairs": {}}), encoding="utf-8")

    code = main(["--update-baseline"], root=root, baseline_path=baseline, tiers=TIERS)

    assert code == 1
    assert json.loads(baseline.read_text())["pairs"] == {}
    assert "by hand" in capsys.readouterr().err


def test_main_init_baseline_writes_the_current_pairs_once(tmp_path):
    root = _tree(
        tmp_path,
        **{"baselith__core__stable_a__x": "from baselith.core.exp_c import a\n"},
    )
    baseline = tmp_path / "baseline.json"

    assert (
        main(["--init-baseline"], root=root, baseline_path=baseline, tiers=TIERS) == 0
    )
    assert load_baseline(baseline) == {(A, C): "eager"}
    assert (
        main(["--init-baseline"], root=root, baseline_path=baseline, tiers=TIERS) == 1
    )
    assert main([], root=root, baseline_path=baseline, tiers=TIERS) == 0


def test_the_real_tree_matches_the_committed_baseline():
    violations = check_tiers(
        REPO_ROOT, baseline=load_baseline(BASELINE_PATH), tiers=PACKAGE_STABILITY
    )

    assert violations == []


@pytest.mark.parametrize("pair", sorted(load_baseline(BASELINE_PATH)))
def test_every_baselined_pair_names_classified_packages(pair):
    assert pair[0] in PACKAGE_STABILITY and pair[1] in PACKAGE_STABILITY
