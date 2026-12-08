"""The evidence-collector registry is a seam of its own.

A plugin that owns evidence registers a collector against
:mod:`baselith.core.compliance.evidence`; whatever consumes the drafts reads the
same registry. Core ships no collector of its own and imports no consumer.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

from baselith.core.compliance import evidence

_REPO_ROOT = Path(__file__).resolve().parents[4]


def test_core_package_exports_the_seam() -> None:
    import baselith.core.compliance as compliance

    for name in (
        "EvidenceDraft",
        "EvidenceOutcome",
        "CollectorSpec",
        "register_evidence_collector",
        "registered_collectors",
    ):
        assert name in compliance.__all__
        assert getattr(compliance, name) is getattr(evidence, name)


def test_a_registered_collector_is_listed_and_described(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(evidence, "_REGISTRY", {})

    async def run() -> evidence.EvidenceDraft:
        return evidence.EvidenceDraft("x", "found nothing wrong")

    evidence.register_evidence_collector(
        "x", run, description="a plugin's own", criteria=("CC1.1",)
    )

    seen = evidence.registered_collectors()
    assert seen["x"].run is run
    assert seen["x"].to_dict() == {
        "name": "x",
        "description": "a plugin's own",
        "criteria": ["CC1.1"],
    }


def test_registering_again_replaces_and_the_listing_is_a_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(evidence, "_REGISTRY", {})

    async def first() -> evidence.EvidenceDraft:
        return evidence.EvidenceDraft("a", "first")

    async def second() -> evidence.EvidenceDraft:
        return evidence.EvidenceDraft("a", "second")

    evidence.register_evidence_collector("a", first, description="d")
    evidence.register_evidence_collector("a", second, description="d")
    listing = evidence.registered_collectors()
    listing.clear()

    assert evidence.registered_collectors()["a"].run is second
    assert evidence.registered_collectors()["a"].criteria == ()


def test_core_ships_no_collector_of_its_own() -> None:
    """A fresh interpreter that imports the package finds the registry empty."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import baselith.core.compliance as c;"
            "print('collectors:' + str(len(c.registered_collectors())))",
        ],
        capture_output=True,
        text=True,
        cwd=_REPO_ROOT,
        env={
            **os.environ,
            "PYTHONPATH": str(_REPO_ROOT)
            + os.pathsep
            + os.environ.get("PYTHONPATH", ""),
        },
        timeout=120,
    )

    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "collectors:0" in proc.stdout


def test_evidence_module_imports_only_the_standard_library() -> None:
    tree = ast.parse(Path(evidence.__file__).read_text(encoding="utf-8"))
    imported = {
        (node.module or "").split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    } | {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }

    assert imported <= set(sys.stdlib_module_names) | {"__future__"}


def test_outcome_values_unchanged() -> None:
    assert {o.name: o.value for o in evidence.EvidenceOutcome} == {
        "OPERATED": "operated",
        "EXCEPTION": "exception",
        "INFORMATIONAL": "informational",
    }
    assert isinstance(evidence.EvidenceOutcome.OPERATED, str)
