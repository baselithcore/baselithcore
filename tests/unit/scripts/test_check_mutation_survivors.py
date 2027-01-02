"""scripts/check_mutation_survivors.py: survivors go down, never up."""

from __future__ import annotations

import importlib.util
import json
import tomllib
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SPEC = importlib.util.spec_from_file_location(
    "check_mutation_survivors", _REPO / "scripts" / "check_mutation_survivors.py"
)
assert _SPEC and _SPEC.loader
guard = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(guard)

_MODULE = "baselith.core.security.secrets"


def _results(*statuses: str, module: str = _MODULE) -> str:
    return "".join(
        f"    {module}.xǁFileSecretsProviderǁ_read__mutmut_{i}: {status}\n"
        for i, status in enumerate(statuses, 1)
    )


@pytest.fixture
def gate(tmp_path: Path):
    """Run the gate on a results text against a baseline of two survivors."""
    baseline = tmp_path / "baseline.json"
    baseline.write_text(
        json.dumps({"_comment": "kept", "modules": {_MODULE: 2}}), encoding="utf-8"
    )

    def run(text: str, *flags: str) -> tuple[int, dict[str, int]]:
        results = tmp_path / "results.txt"
        results.write_text(text, encoding="utf-8")
        code = guard.main([str(results), "--baseline", str(baseline), *flags])
        saved = json.loads(baseline.read_text(encoding="utf-8"))
        assert saved["_comment"] == "kept"
        return code, saved["modules"]

    return run


def test_the_frozen_number_passes(gate) -> None:
    text = _results("killed", "timeout", "survived", "survived")
    assert gate(text) == (0, {_MODULE: 2})


@pytest.mark.parametrize("status", ["survived", "no tests", "suspicious", "segfault"])
def test_one_more_unnoticed_mutant_fails(gate, capsys, status: str) -> None:
    text = _results("killed", "survived", "survived", status)
    assert gate(text) == (1, {_MODULE: 2})
    assert f"{_MODULE}: 3 surviving" in capsys.readouterr().err


def test_the_baseline_can_be_lowered_but_never_raised(gate) -> None:
    grown = _results("killed", "survived", "survived", "survived")
    assert gate(grown, "--update-baseline") == (1, {_MODULE: 2})

    improved = _results("killed", "killed", "survived")
    assert gate(improved) == (0, {_MODULE: 2})
    assert gate(improved, "--update-baseline") == (0, {_MODULE: 1})


@pytest.mark.parametrize(
    "text",
    [
        "",
        # The default listing leaves the killed ones out: nothing proves a run.
        _results("survived", "survived"),
        _results("killed", "not checked"),
        _results("killed", "check was interrupted by user"),
    ],
)
def test_a_run_that_did_not_finish_is_not_a_good_result(gate, text: str) -> None:
    assert gate(text)[0] == 1


def test_a_module_nobody_froze_starts_at_zero(gate) -> None:
    known = _results("killed")
    assert gate(known + _results("killed", module="baselith.core.new"))[0] == 0
    assert gate(known + _results("killed", "survived", module="baselith.core.new"))[0]


def test_the_baseline_covers_exactly_the_mutated_modules() -> None:
    config = tomllib.loads((_REPO / "pyproject.toml").read_text(encoding="utf-8"))
    mutated = {
        path.removesuffix(".py").replace("/", ".")
        for path in config["tool"]["mutmut"]["only_mutate"]
    }
    frozen = json.loads(guard.BASELINE_PATH.read_text(encoding="utf-8"))["modules"]
    assert frozen.keys() == mutated
