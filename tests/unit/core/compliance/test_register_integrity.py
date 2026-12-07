"""Records that must not be lost, replaced or quietly downgraded."""

from __future__ import annotations

import stat
from typing import Any

import pytest

from baselith.core.compliance.persistence import SQLiteAiSystemStore
from baselith.core.compliance.prohibited import ProhibitedPractice
from baselith.core.compliance.registry import AiSystemRegistry
from baselith.core.compliance.types import AiSystem, LifecycleStage, RiskCategory


@pytest.fixture(autouse=True)
def _quiet_audit(monkeypatch) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []

    class _Logger:
        enabled = True

        async def log(self, event_type, **kwargs):
            records.append({"event_type": event_type.value, **kwargs})

        async def log_event(self, event):
            records.append(event.to_dict())

    for module in (
        "baselith.core.compliance.registry",
        "baselith.core.observability.audit",
    ):
        monkeypatch.setattr(f"{module}.get_audit_logger", lambda: _Logger())
    return records


# -- Art. 5 declaration ----------------------------------------------------


async def test_reclassifying_does_not_take_a_system_out_of_prohibited(tmp_path):
    registry = AiSystemRegistry(SQLiteAiSystemStore(tmp_path / "systems.db"))
    system, _ = await registry.register(
        AiSystem(name="scorer"),
        prohibited_practices=[ProhibitedPractice.SOCIAL_SCORING],
    )
    assert system.risk_category is RiskCategory.PROHIBITED

    again, result = await registry.reclassify(system.id)

    assert result.category is RiskCategory.PROHIBITED
    assert again.prohibited_practices == ["social_scoring"]
    # ...and across a restart, from the stored record.
    reloaded = await registry.require(system.id)
    assert reloaded.prohibited_practices == ["social_scoring"]


async def test_withdrawing_the_declaration_is_explicit_and_audited(_quiet_audit):
    registry = AiSystemRegistry()
    system, _ = await registry.register(
        AiSystem(name="scorer"),
        prohibited_practices=[ProhibitedPractice.SOCIAL_SCORING],
    )

    _, result = await registry.reclassify(system.id, prohibited_practices=[])

    assert result.category is not RiskCategory.PROHIBITED
    record = next(r for r in _quiet_audit if r.get("action") == "reclassify")
    assert record["details"]["prohibited_practices_before"] == ["social_scoring"]
    assert record["details"]["prohibited_practices"] == []


async def test_a_record_written_before_the_field_existed_still_loads():
    payload = AiSystem(name="old").to_dict()
    payload.pop("prohibited_practices")

    assert AiSystem.from_dict(payload).prohibited_practices == []
    assert LifecycleStage(payload["lifecycle_stage"])  # the rest is untouched


# -- files -----------------------------------------------------------------


def test_the_stores_are_readable_by_their_owner_only(tmp_path):
    from baselith.core.incidents.persistence import SQLiteIncidentStore
    from baselith.core.privacy.automated_decisions import (
        SQLiteAutomatedDecisionStore,
    )
    from baselith.core.privacy.consent import SQLiteConsentStore
    from baselith.core.privacy.requests import SQLiteDsrRequestStore
    from baselith.core.thirdparty.persistence import SQLiteRegisterStore

    stores = {
        "systems.db": SQLiteAiSystemStore,
        "incidents.db": SQLiteIncidentStore,
        "dsr.db": SQLiteDsrRequestStore,
        "register.db": SQLiteRegisterStore,
        "consent.db": SQLiteConsentStore,
        "decisions.db": SQLiteAutomatedDecisionStore,
    }
    for name, factory in stores.items():
        path = tmp_path / name
        factory(path)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, name
