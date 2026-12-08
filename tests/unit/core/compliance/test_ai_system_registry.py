"""Tests for the AI system registry."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from baselith.core.compliance.persistence import (
    SQLiteAiSystemStore,
)
from baselith.core.compliance.prohibited import ProhibitedPractice
from baselith.core.compliance.registry import AiSystemNotFoundError, AiSystemRegistry
from baselith.core.compliance.types import (
    AiSystem,
    AnnexIIIArea,
    ConformityRecord,
    LifecycleStage,
    RiskCategory,
)


@pytest.fixture
def registry():
    return AiSystemRegistry()


class TestRegistry:
    async def test_register_derives_and_stores_the_category(self, registry):
        system, result = await registry.register(
            AiSystem(name="cv-screener", annex_iii_areas=[AnnexIIIArea.EMPLOYMENT])
        )
        assert system.risk_category is RiskCategory.HIGH_RISK
        assert result is not None and result.requires_registration
        assert system.classified_at is not None
        assert await registry.get(system.id) is not None

    async def test_operator_can_pin_the_category(self, registry):
        system, result = await registry.register(
            AiSystem(name="pinned", risk_category=RiskCategory.HIGH_RISK),
            classify=False,
        )
        assert result is None
        assert system.risk_category is RiskCategory.HIGH_RISK
        assert system.classified_at is None

    async def test_prohibited_declaration_is_recorded_not_raised(self, registry):
        system, result = await registry.register(
            AiSystem(name="scorer"),
            prohibited_practices=[ProhibitedPractice.SOCIAL_SCORING],
        )
        assert system.risk_category is RiskCategory.PROHIBITED
        assert result is not None and result.category is RiskCategory.PROHIBITED

    async def test_reclassification_reflects_changed_facts(self, registry):
        system, _ = await registry.register(AiSystem(name="s"))
        assert system.risk_category is RiskCategory.MINIMAL_RISK
        system.annex_iii_areas = [AnnexIIIArea.ESSENTIAL_SERVICES]
        updated, result = await registry.reclassify(system.id)
        assert updated.risk_category is RiskCategory.HIGH_RISK
        assert "Annex III" in " ".join(result.citations)

    async def test_lifecycle_stamps_the_market_date(self, registry):
        system, _ = await registry.register(AiSystem(name="s"))
        updated = await registry.advance_lifecycle(
            system.id, LifecycleStage.PLACED_ON_MARKET
        )
        assert updated.placed_on_market_at is not None
        withdrawn = await registry.advance_lifecycle(
            system.id, LifecycleStage.WITHDRAWN
        )
        assert withdrawn.withdrawn_at is not None

    async def test_pending_eu_registration_is_surfaced(self, registry):
        await registry.register(
            AiSystem(name="hr", annex_iii_areas=[AnnexIIIArea.EMPLOYMENT])
        )
        pending = await registry.unregistered_with_authority()
        assert len(pending) == 1

    async def test_registered_system_drops_off_the_pending_list(self, registry):
        system, _ = await registry.register(
            AiSystem(
                name="hr",
                annex_iii_areas=[AnnexIIIArea.EMPLOYMENT],
                conformity=ConformityRecord(
                    eu_database_registration_at=datetime.now(UTC),
                    eu_database_id="EU-123",
                ),
            )
        )
        assert await registry.unregistered_with_authority() == []
        assert system.requires_registration is True

    async def test_withdrawn_systems_are_not_pending(self, registry):
        system, _ = await registry.register(
            AiSystem(name="hr", annex_iii_areas=[AnnexIIIArea.EMPLOYMENT])
        )
        await registry.advance_lifecycle(system.id, LifecycleStage.WITHDRAWN)
        assert await registry.unregistered_with_authority() == []

    async def test_summary_rolls_up_the_inventory(self, registry):
        await registry.register(AiSystem(name="a", interacts_with_humans=True))
        await registry.register(
            AiSystem(name="b", annex_iii_areas=[AnnexIIIArea.BIOMETRICS])
        )
        summary = await registry.summary()
        assert summary["total"] == 2
        assert summary["by_category"]["high_risk"] == 1
        assert len(summary["pending_eu_registration"]) == 1

    async def test_obligations_follow_the_category(self, registry):
        system, _ = await registry.register(
            AiSystem(name="s", annex_iii_areas=[AnnexIIIArea.MIGRATION])
        )
        assert any("Art. 11" in o for o in await registry.obligations(system.id))

    async def test_unknown_system_raises(self, registry):
        with pytest.raises(AiSystemNotFoundError):
            await registry.require("nope")

    async def test_round_trips_through_sqlite(self, tmp_path):
        store = SQLiteAiSystemStore(tmp_path / "systems.db")
        reg = AiSystemRegistry(store=store)
        system, _ = await reg.register(
            AiSystem(name="persisted", annex_iii_areas=[AnnexIIIArea.EDUCATION])
        )
        store.close()

        reopened = SQLiteAiSystemStore(tmp_path / "systems.db")
        try:
            restored = await reopened.get(system.id)
            assert restored is not None
            assert restored.name == "persisted"
            assert restored.risk_category is RiskCategory.HIGH_RISK
            assert await reopened.delete(system.id) is True
        finally:
            reopened.close()
