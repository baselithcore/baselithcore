"""The connectors package's promised surface: resolvable, unique, documented."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import baselith.core.connectors as connectors

pytestmark = [pytest.mark.unit]

DOCS = (
    Path(__file__).resolve().parents[4]
    / "mkdocs-site"
    / "docs"
    / "core-modules"
    / "connectors.md"
)


def test_the_list_has_no_duplicates():
    assert len(connectors.__all__) == len(set(connectors.__all__))


@pytest.mark.parametrize("name", sorted(connectors.__all__))
def test_each_promised_name_resolves(name):
    assert getattr(connectors, name) is not None


@pytest.mark.parametrize("name", sorted(connectors.__all__))
def test_every_promised_name_is_documented(name):
    text = DOCS.read_text(encoding="utf-8")

    assert re.search(rf"\b{re.escape(name)}\b", text), f"{name} is not on connectors.md"


def test_the_registry_reset_is_a_test_helper_not_a_promise():
    from baselith.core.connectors import reset_connector_registry

    assert callable(reset_connector_registry)
    assert "reset_connector_registry" not in connectors.__all__


def test_the_reset_helper_still_works_through_the_registry_module():
    from baselith.core.connectors import get_connector_registry
    from baselith.core.connectors.registry import reset_connector_registry

    first = get_connector_registry()
    reset_connector_registry()

    assert get_connector_registry() is not first
