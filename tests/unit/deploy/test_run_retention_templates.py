"""The production templates bound how long finished runs are kept, and apply it."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from dotenv import dotenv_values

from baselith.core.api import _regulatory_startup as startup
from baselith.core.config import retention as retention_config
from baselith.core.config.retention import RetentionConfig

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
NAMES = ("RETENTION_CHECKPOINT_DAYS", "RETENTION_TOOL_LEDGER_DAYS")


def _compose() -> dict[str, str]:
    """What the ``api`` container of compose.prod.yaml is given."""
    api = yaml.safe_load((ROOT / "compose.prod.yaml").read_text())["services"]["api"]
    given = dotenv_values(ROOT / api["env_file"], interpolate=False)
    inline = dict(line.partition("=")[::2] for line in api["environment"])
    return {**{k: str(v) for k, v in given.items()}, **inline}


def _helm() -> dict[str, str]:
    """What every pod of the chart is given."""
    values = (ROOT / "deploy/helm/baselithcore/values.yaml").read_text()
    config: dict[str, str] = yaml.safe_load(values)["config"]
    return config


@pytest.mark.parametrize("template", [_compose, _helm])
def test_runs_are_kept_for_90_days_and_the_sweep_starts(
    template, monkeypatch: pytest.MonkeyPatch
) -> None:
    given = template()
    assert [given[name] for name in NAMES] == ["90", "90"]

    for name in NAMES:
        monkeypatch.setenv(name, given[name])
    config = RetentionConfig(_env_file=None)
    assert (config.checkpoint_days, config.tool_ledger_days) == (90, 90)

    started: list[bool] = []
    monkeypatch.setattr(
        "baselith.core.privacy.scheduler.RetentionScheduler",
        lambda horizon, runtime: SimpleNamespace(start=lambda: started.append(runtime)),
    )
    monkeypatch.setattr(retention_config, "get_retention_config", lambda: config)
    startup.start_retention_scheduler(SimpleNamespace(state=SimpleNamespace()))
    assert started == [True]


def test_the_default_in_code_keeps_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    config = RetentionConfig(_env_file=None)
    assert (config.checkpoint_days, config.tool_ledger_days) == (0, 0)
