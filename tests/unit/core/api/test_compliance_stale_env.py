"""Variables of the removed governance artefacts must not break startup.

An operator upgrading from a release that ran the Art. 72 review sweep, or kept
the FRIA, ROPA and SOC 2 stores in files of their own, still has those
``COMPLIANCE_*`` variables in the environment. They bind nothing any more; the
application builds and starts exactly as it would without them, and no sweep is
scheduled on their account.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI

from baselith.core.api.startup_checks import (
    start_regulatory_subsystems,
    stop_regulatory_subsystems,
)
from baselith.core.compliance import ComplianceProfile
from baselith.core.config.compliance import (
    ComplianceConfig,
    get_compliance_config,
    reset_compliance_config,
)

#: Variables that no field binds once the artefacts are gone.
STALE = (
    "COMPLIANCE_FRIA_DB_PATH",
    "COMPLIANCE_ROPA_DB_PATH",
    "COMPLIANCE_SOC2_DB_PATH",
    "COMPLIANCE_PROVIDER_NAME",
    "COMPLIANCE_PROVIDER_CONTACT",
    "COMPLIANCE_DPO_CONTACT",
    "COMPLIANCE_DOCUMENTS_DB_PATH",
    "COMPLIANCE_RISK_DB_PATH",
    "COMPLIANCE_INSTRUCTIONS_DB_PATH",
    "COMPLIANCE_POST_MARKET_DB_PATH",
    "COMPLIANCE_DPIA_DB_PATH",
    "COMPLIANCE_POST_MARKET_SWEEP_ENABLED",
)


@pytest.fixture(autouse=True)
def _config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("COMPLIANCE_ENABLED", "true")
    monkeypatch.setenv("COMPLIANCE_POST_MARKET_SWEEP_ENABLED", "true")
    for name in STALE:
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    reset_compliance_config()
    yield
    reset_compliance_config()


def test_stale_sweep_env_does_not_break_boot() -> None:
    app = FastAPI()

    start_regulatory_subsystems(app)

    assert app.state.compliance_profile.profile is ComplianceProfile.OFF
    # The sweep itself is gone: nothing was started on behalf of the variable.
    assert not hasattr(app.state, "post_market_scheduler")


async def test_stale_sweep_env_does_not_break_shutdown() -> None:
    app = FastAPI()
    start_regulatory_subsystems(app)

    await stop_regulatory_subsystems(app)


def test_the_configuration_loads_and_ignores_the_stale_variables() -> None:
    config = get_compliance_config()

    assert config.enabled is True
    for field in (
        "fria_db_path",
        "ropa_db_path",
        "soc2_db_path",
        "provider_name",
        "provider_contact",
        "dpo_contact",
        "documents_db_path",
        "risk_db_path",
        "instructions_db_path",
        "post_market_db_path",
        "dpia_db_path",
        "post_market_sweep_enabled",
    ):
        assert field not in ComplianceConfig.model_fields, field
        assert not hasattr(config, field), field


def test_no_sweep_is_exported_from_the_startup_module() -> None:
    import baselith.core.api.startup_checks as startup_checks

    assert not hasattr(startup_checks, "start_post_market_sweep")
    assert not hasattr(startup_checks, "stop_post_market_sweep")
    assert "start_post_market_sweep" not in startup_checks.__all__
    assert "stop_post_market_sweep" not in startup_checks.__all__


def test_the_application_builds_with_the_stale_variables(
    tmp_path: Path,
) -> None:
    """The real factory, in a fresh interpreter, with a hostile environment."""
    import os
    import subprocess
    import sys

    env = os.environ.copy()
    env.update(
        {
            "COMPLIANCE_ENABLED": "true",
            "COMPLIANCE_POST_MARKET_SWEEP_ENABLED": "true",
            "POSTGRES_ENABLED": "false",
            "TRUSTED_HOSTS": '["testserver"]',
            "PYTHONPATH": str(Path(__file__).resolve().parents[4])
            + os.pathsep
            + env.get("PYTHONPATH", ""),
        }
    )
    for name in STALE:
        env[name] = str(tmp_path / name.lower())
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "from baselith.core.api.factory import create_app;"
            "app = create_app();"
            "print('built:' + str(bool(app.openapi()['paths'])))",
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(Path(__file__).resolve().parents[4]),
        timeout=300,
    )

    assert proc.returncode == 0, proc.stderr[-4000:]
    assert "built:True" in proc.stdout
