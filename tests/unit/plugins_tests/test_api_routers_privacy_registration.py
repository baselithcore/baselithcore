"""The api_routers plugin registers the DSR providers a deployment can serve.

The relational provider needs Postgres. The run-state provider follows the
checkpoint backend, which may be a SQLite file or memory on a deployment with no
Postgres at all, so it must not be skipped with the relational one.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from baselith.core.privacy.service import _registry
from baselith.plugins.api_routers.plugin import ApiRoutersPlugin


@pytest.fixture(autouse=True)
def _clean_registry():
    yield
    for name in ("run_state", "postgres"):
        _registry.unregister(name)


def _configure(monkeypatch, *, privacy: bool, postgres: bool) -> None:
    import baselith.core.config.privacy as privacy_config
    import baselith.core.config.storage as storage_config

    monkeypatch.setattr(
        privacy_config, "get_privacy_config", lambda: SimpleNamespace(enabled=privacy)
    )
    monkeypatch.setattr(
        storage_config,
        "get_storage_config",
        lambda: SimpleNamespace(postgres_enabled=postgres),
    )


def _names() -> set[str]:
    return {provider.name for provider in _registry.all()}


def test_privacy_off_registers_nothing(monkeypatch) -> None:
    _configure(monkeypatch, privacy=False, postgres=True)
    ApiRoutersPlugin._register_privacy_providers()
    assert not {"run_state", "postgres"} & _names()


def test_with_postgres_both_providers_are_registered(monkeypatch) -> None:
    _configure(monkeypatch, privacy=True, postgres=True)
    ApiRoutersPlugin._register_privacy_providers()
    assert {"run_state", "postgres"} <= _names()


def test_without_postgres_the_run_state_provider_still_is(monkeypatch) -> None:
    _configure(monkeypatch, privacy=True, postgres=False)
    ApiRoutersPlugin._register_privacy_providers()
    assert "run_state" in _names()
    assert "postgres" not in _names()
