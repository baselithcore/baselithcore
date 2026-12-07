"""The governance artefacts are leaving ``baselith.core.compliance``: old paths warn.

Release A announces; nothing is removed. Every name that is going keeps
resolving through the package, to the very same object, and says so with a
``DeprecationWarning`` that names the release that removes it. The names that
stay (types, registry, classification, prohibited practices, the deployment
profile and the evidence-collector seam) are eager and silent, and importing a
*submodule* never warns.
"""

from __future__ import annotations

import subprocess
import sys
import warnings
from importlib import import_module
from pathlib import Path

import pytest

import baselith.core.compliance as compliance
from baselith.core.compliance import soc2
from baselith.core.compliance._moved import MOVED, MOVED_SOC2, resolve_moved

REPO_ROOT = Path(__file__).resolve().parents[4]

PACKAGE = "baselith.core.compliance"
SOC2_PACKAGE = "baselith.core.compliance.soc2"
SEAM = "baselith.core.compliance.evidence"
PERSISTENCE = "baselith.core.compliance.persistence"

#: The 31 names the package keeps: eager imports, no warning.
STAYING = frozenset(
    {
        "AiSystem",
        "AnnexIIIArea",
        "Art6Derogation",
        "ConformityRecord",
        "LifecycleStage",
        "OperatorRole",
        "RiskCategory",
        "ProhibitedPractice",
        "ProhibitedPracticeError",
        "ProhibitionScreening",
        "screen_practices",
        "enforce_practices",
        "ClassificationResult",
        "classify_system",
        "obligations_for",
        "AiSystemRegistry",
        "AiSystemStore",
        "InMemoryAiSystemStore",
        "AiSystemNotFoundError",
        "get_ai_system_registry",
        "reset_ai_system_registry",
        "ComplianceProfile",
        "ComplianceProfileError",
        "ProfileReport",
        "evaluate_profile",
        "enforce_profile",
        "CollectorSpec",
        "EvidenceDraft",
        "EvidenceOutcome",
        "register_evidence_collector",
        "registered_collectors",
    }
)

#: What ``soc2`` re-exports from the seam: reading them there points at it.
SEAM_NAMES_VIA_SOC2 = (
    "CollectorSpec",
    "EvidenceDraft",
    "EvidenceOutcome",
    "register_evidence_collector",
    "registered_collectors",
)


#: ``-W action:message:category``. The message is a literal prefix, so this
#: makes the warnings of this package fatal and leaves a dependency's alone.
_FATAL_COMPLIANCE_WARNING = "error:baselith.core.compliance.:DeprecationWarning"


def _run(code: str) -> subprocess.CompletedProcess[str]:
    """Run *code* in a fresh interpreter where this package's warning is fatal."""
    return subprocess.run(
        [sys.executable, "-W", _FATAL_COMPLIANCE_WARNING, "-c", code],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=120,
        check=False,
    )


# -- the package ------------------------------------------------------------


def test_leaving_name_warns_with_removal_version() -> None:
    with pytest.warns(DeprecationWarning, match="removed in 1.7"):
        service_type = getattr(compliance, "FriaService")  # noqa: B009

    documents = import_module("baselith.core.compliance.documents")
    assert service_type is documents.FriaService


@pytest.mark.parametrize("name", sorted(MOVED))
def test_every_leaving_name_still_resolves_to_its_defining_object(name: str) -> None:
    with pytest.warns(DeprecationWarning) as caught:
        value = getattr(compliance, name)

    assert value is getattr(import_module(MOVED[name]), name)
    message = str(caught[0].message)
    assert f"{PACKAGE}.{name} is deprecated since 1.6" in message
    assert "will be removed in 1.7" in message
    assert " use " not in message  # no replacement is shipped in this package


def test_the_warning_points_at_the_importing_line() -> None:
    with pytest.warns(DeprecationWarning) as caught:
        getattr(compliance, "RopaService")  # noqa: B009

    assert caught[0].filename == __file__


def test_a_leaving_name_warns_on_every_access() -> None:
    for _ in range(2):
        with pytest.warns(DeprecationWarning):
            getattr(compliance, "DpiaService")  # noqa: B009


def test_staying_name_is_silent() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for name in STAYING:
            assert getattr(compliance, name) is not None


def test_importing_the_package_is_silent() -> None:
    result = _run(
        "import baselith.core.compliance as c\n"
        "from baselith.core.compliance import AiSystem, EvidenceDraft, evaluate_profile\n"
        "assert 'FriaService' not in vars(c)\n"
    )
    assert result.returncode == 0, result.stderr


def test_importing_a_submodule_is_silent() -> None:
    result = _run(
        "import baselith.core.compliance.documents\n"
        "from baselith.core.compliance import persistence, documents, fria\n"
        "from baselith.core.compliance.documents import FriaService\n"
        "import baselith.core.compliance.soc2.service\n"
        "from baselith.core.compliance.soc2 import service, collectors, types\n"
        "from baselith.core.compliance.soc2.service import Soc2Service\n"
    )
    assert result.returncode == 0, result.stderr


def test_every_exported_name_is_staying_or_leaving() -> None:
    assert len(STAYING) == 31
    assert len(MOVED) == 44
    assert set(compliance.__all__) == STAYING | set(MOVED)
    assert len(compliance.__all__) == len(set(compliance.__all__)) == 75


def test_unknown_names_raise_a_plain_attribute_error() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(AttributeError, match="no_such_name"):
            getattr(compliance, "no_such_name")  # noqa: B009
        assert not hasattr(compliance, "no_such_name")
        with pytest.raises(AttributeError):
            resolve_moved(PACKAGE, "no_such_name")


def test_a_submodule_is_still_reachable_from_the_package() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        from baselith.core.compliance import persistence

        assert persistence is import_module("baselith.core.compliance.persistence")
        assert hasattr(compliance, "persistence")
        assert getattr(compliance, "persistence") is persistence  # noqa: B009


def test_the_table_only_names_modules_that_define_the_name() -> None:
    for name, module in MOVED.items():
        assert module.startswith(PACKAGE + "."), name
        assert hasattr(import_module(module), name), name


def test_resolving_for_an_unknown_package_is_refused() -> None:
    with pytest.raises(ValueError, match="baselith.core.nothing"):
        resolve_moved("baselith.core.nothing", "FriaService")


def test_resolve_moved_carries_the_alternative_into_the_message() -> None:
    with pytest.warns(DeprecationWarning, match="use somewhere.else instead"):
        resolve_moved(PACKAGE, "FriaService", alternative="somewhere.else")


# -- the soc2 package -------------------------------------------------------


def test_soc2_package_access_warns_but_submodule_import_does_not() -> None:
    with pytest.warns(DeprecationWarning, match="removed in 1.7"):
        service_type = soc2.Soc2Service

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        from baselith.core.compliance.soc2 import service

        assert service is import_module("baselith.core.compliance.soc2.service")
        assert service.Soc2Service is service_type


def test_every_soc2_export_is_in_the_table() -> None:
    assert set(soc2.__all__) == set(MOVED_SOC2)
    assert len(soc2.__all__) == len(set(soc2.__all__))
    for name, module in MOVED_SOC2.items():
        assert module.startswith(SOC2_PACKAGE + "."), name
        assert hasattr(import_module(module), name), name


@pytest.mark.parametrize("name", sorted(MOVED_SOC2))
def test_every_soc2_name_still_resolves_to_its_object(name: str) -> None:
    with pytest.warns(DeprecationWarning) as caught:
        value = getattr(soc2, name)

    assert value is getattr(import_module(MOVED_SOC2[name]), name)
    message = str(caught[0].message)
    assert f"{SOC2_PACKAGE}.{name} is deprecated since 1.6" in message
    assert "will be removed in 1.7" in message


@pytest.mark.parametrize("name", SEAM_NAMES_VIA_SOC2)
def test_seam_names_read_through_soc2_point_at_the_seam(name: str) -> None:
    with pytest.warns(DeprecationWarning, match=f"use {SEAM} instead"):
        value = getattr(soc2, name)

    assert value is getattr(import_module(SEAM), name)


#: Re-exported through ``soc2`` from a module that stays.
STAYING_VIA_SOC2 = frozenset({*SEAM_NAMES_VIA_SOC2, "RecordExistsError"})


@pytest.mark.parametrize("name", sorted(set(MOVED_SOC2) - STAYING_VIA_SOC2))
def test_other_soc2_names_name_no_replacement(name: str) -> None:
    with pytest.warns(DeprecationWarning) as caught:
        getattr(soc2, name)

    assert " use " not in str(caught[0].message)


def test_record_exists_error_read_through_soc2_points_at_persistence() -> None:
    persistence = import_module("baselith.core.compliance.persistence")

    with pytest.warns(DeprecationWarning, match=f"use {PERSISTENCE} instead") as caught:
        value = soc2.RecordExistsError

    assert value is persistence.RecordExistsError
    assert f"{SOC2_PACKAGE}.RecordExistsError is deprecated since 1.6" in str(
        caught[0].message
    )


def test_soc2_unknown_names_raise_a_plain_attribute_error() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert not hasattr(soc2, "no_such_name")
        assert hasattr(soc2, "service")  # a submodule, not a moved name
        with pytest.raises(AttributeError):
            resolve_moved(SOC2_PACKAGE, "FriaService")
