"""The evidence-collector registry is a seam of its own, independent of ``soc2``.

A plugin that owns evidence registers a collector against
:mod:`baselith.core.compliance.evidence`; the SOC 2 package reads the same
registry. The old ``soc2`` import paths keep resolving to the very same objects.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from baselith.core.compliance import evidence, soc2
from baselith.core.compliance.soc2 import collectors as soc2_collectors
from baselith.core.compliance.soc2 import types as soc2_types

#: What core ships. A change here is a behaviour change, not a refactor.
BUILTIN_COLLECTORS = frozenset(
    {
        "audit_chain",
        "declared_posture",
        "incident_register",
        "plugin_integrity",
        "vendor_register",
    }
)

SOC2_PACKAGE = "baselith.core.compliance.soc2"


def test_old_and_new_paths_are_the_same_objects() -> None:
    # The package-level ``soc2`` path is the announced-for-removal one: it still
    # resolves to the same objects, and it says so.
    with pytest.warns(DeprecationWarning):
        assert soc2.EvidenceDraft is evidence.EvidenceDraft
    with pytest.warns(DeprecationWarning):
        assert soc2.EvidenceOutcome is evidence.EvidenceOutcome
    with pytest.warns(DeprecationWarning):
        assert soc2.CollectorSpec is evidence.CollectorSpec
    with pytest.warns(DeprecationWarning):
        assert soc2.register_evidence_collector is evidence.register_evidence_collector
    with pytest.warns(DeprecationWarning):
        assert soc2.registered_collectors is evidence.registered_collectors

    assert soc2_collectors.EvidenceDraft is evidence.EvidenceDraft
    assert soc2_collectors.CollectorSpec is evidence.CollectorSpec
    assert soc2_collectors.Collector is evidence.Collector
    assert (
        soc2_collectors.register_evidence_collector
        is evidence.register_evidence_collector
    )
    assert soc2_collectors.registered_collectors is evidence.registered_collectors
    assert soc2_types.EvidenceOutcome is evidence.EvidenceOutcome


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


def test_collector_registered_on_the_seam_is_seen_by_soc2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(evidence, "_REGISTRY", dict(evidence._REGISTRY))

    async def run() -> evidence.EvidenceDraft:
        return evidence.EvidenceDraft("x", "found nothing wrong")

    evidence.register_evidence_collector(
        "x", run, description="a plugin's own", criteria=("CC1.1",)
    )

    seen = soc2_collectors.registered_collectors()
    assert seen["x"].run is run
    assert seen["x"].to_dict() == {
        "name": "x",
        "description": "a plugin's own",
        "criteria": ["CC1.1"],
    }
    with pytest.warns(DeprecationWarning):
        assert soc2.registered_collectors()["x"] is seen["x"]


def _soc2_imports(source: str) -> list[str]:
    """Every import in *source* that reaches the ``soc2`` package."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if _is_soc2(a.name)]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                found.append("." * node.level + (node.module or ""))
            elif node.module and _is_soc2(node.module):
                found.append(node.module)
            elif node.module == "baselith.core.compliance":
                found += [
                    f"{node.module}.{a.name}" for a in node.names if a.name == "soc2"
                ]
    return found


def _is_soc2(module: str) -> bool:
    return module == SOC2_PACKAGE or module.startswith(SOC2_PACKAGE + ".")


def test_evidence_module_does_not_import_soc2() -> None:
    source = Path(evidence.__file__).read_text(encoding="utf-8")
    assert _soc2_imports(source) == []


def test_the_import_scan_catches_every_spelling() -> None:
    assert _soc2_imports("import baselith.core.compliance.soc2.types") != []
    assert _soc2_imports("from baselith.core.compliance.soc2 import types") != []
    assert _soc2_imports("from baselith.core.compliance import soc2") != []
    assert _soc2_imports("from .soc2 import types") != []
    assert _soc2_imports("from baselith.core.compliance import evidence") == []


def test_builtin_collector_names_unchanged() -> None:
    # Importing ``soc2`` (above) is what registers the built-ins.
    assert set(evidence.registered_collectors()) == BUILTIN_COLLECTORS


def test_outcome_values_unchanged() -> None:
    assert {o.name: o.value for o in evidence.EvidenceOutcome} == {
        "OPERATED": "operated",
        "EXCEPTION": "exception",
        "INFORMATIONAL": "informational",
    }
    assert isinstance(evidence.EvidenceOutcome.OPERATED, str)
