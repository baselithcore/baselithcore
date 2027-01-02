"""The migration hook Job, and the values that take it out of a rollback.

The Job runs in whatever image the release is moving to, which on a rollback
is an older one facing a schema it does not know. ``baselith db migrate``
handles that; the bare ``alembic`` CLI fails the hook and keeps the release
that is being rolled back from in service. Releases up to 1.10.0 fail either
way, so the rollback runbook turns the Job off for them, and the pods must
then not migrate at boot instead.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

CHART_DIR = Path(__file__).resolve().parents[3] / "deploy" / "helm" / "baselithcore"


def _render(*args: str) -> list[dict[str, Any]]:
    helm = shutil.which("helm")
    if helm is None:  # pragma: no cover — depends on the host toolchain
        pytest.skip("helm binary not available")
    result = subprocess.run(
        [helm, "template", "release", str(CHART_DIR), *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _named(docs: list[dict[str, Any]], kind: str, suffix: str) -> list[dict[str, Any]]:
    return [
        doc
        for doc in docs
        if doc["kind"] == kind and doc["metadata"]["name"].endswith(suffix)
    ]


def test_the_hook_runs_the_locked_rollback_aware_migration() -> None:
    (job,) = _named(_render(), "Job", "-migrate")

    (container,) = job["spec"]["template"]["spec"]["containers"]
    assert container["command"] == ["baselith", "db", "migrate"]


def test_the_rollback_values_leave_the_schema_alone() -> None:
    docs = _render(
        "--set",
        "migrations.enabled=false",
        "--set-string",
        "config.DB_MIGRATIONS_ON_STARTUP=false",
    )

    assert _named(docs, "Job", "-migrate") == []
    settings = [
        doc["data"]["DB_MIGRATIONS_ON_STARTUP"]
        for doc in docs
        if doc["kind"] == "ConfigMap" and "DB_MIGRATIONS_ON_STARTUP" in doc["data"]
    ]
    assert settings and set(settings) == {"false"}
