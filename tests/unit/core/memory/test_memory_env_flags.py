"""Memory on/off flags read through the shared boolean parser.

An empty value used to switch TTL enforcement off although its default is on.
"""

from __future__ import annotations

import pytest

from baselith.core.memory.lifecycle import ttl_enforcement_enabled


@pytest.mark.parametrize("value", ["", "  ", "garbage"])
def test_ttl_enforcement_keeps_its_default_on_empty_or_unknown(monkeypatch, value):
    monkeypatch.setenv("BASELITH_MEMORY_TTL_ENFORCE", value)
    assert ttl_enforcement_enabled() is True


@pytest.mark.parametrize("value", ["0", "false", "OFF", " no "])
def test_ttl_enforcement_can_still_be_switched_off(monkeypatch, value):
    monkeypatch.setenv("BASELITH_MEMORY_TTL_ENFORCE", value)
    assert ttl_enforcement_enabled() is False
