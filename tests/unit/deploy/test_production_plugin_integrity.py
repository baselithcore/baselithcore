"""The production assets turn on strict plugin integrity.

Production already refuses an *unsigned* plugin. Strict mode closes the other
half: a plugin whose ``integrity_sha256`` matches only a superseded hash
surface (one that does not cover every file the plugin loads) loads with a
warning outside it, so a tree edited under a still-valid old digest would run.
"""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
FLAG = "BASELITH_REQUIRE_SIGNED_PLUGINS"


def test_the_production_env_file_requires_current_integrity():
    lines = (
        (ROOT / "configs" / ".env.production").read_text(encoding="utf-8").splitlines()
    )

    assert f"{FLAG}=true" in [line.strip() for line in lines]


def test_the_helm_production_values_require_current_integrity():
    values = yaml.safe_load(
        (
            ROOT / "deploy" / "helm" / "baselithcore" / "values-production.yaml"
        ).read_text(encoding="utf-8")
    )

    assert values["config"][FLAG] == "true"


def test_the_flag_is_one_the_loader_reads():
    source = (ROOT / "baselith" / "core" / "plugins" / "integrity_policy.py").read_text(
        encoding="utf-8"
    )

    assert FLAG in source
