"""Moving a prompt label to another version is audited, with before and after."""

from __future__ import annotations

import pytest

from baselith.core.context import reset_user_context, set_user_context
from baselith.core.observability import audit as audit_module
from baselith.core.observability.audit import (
    AuditEventType,
    flush_pending_audit_events,
)
from baselith.core.prompts.registry import PromptRegistry
from baselith.core.prompts.sync import PromptSynchronizer
from baselith.core.prompts.types import PromptNotFoundError, PromptVersion

pytestmark = [pytest.mark.unit]


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list = []

    async def write(self, event) -> None:
        self.events.append(event)


@pytest.fixture
def audit_sink(monkeypatch):
    sink = _RecordingSink()
    logger = audit_module.AuditLogger(sinks=[sink])
    monkeypatch.setattr(audit_module, "get_audit_logger", lambda: logger)
    return sink


class FakeBackend:
    def __init__(self) -> None:
        self.versions: dict[tuple[str, str], PromptVersion] = {}
        self.labels: dict[tuple[str, str], str] = {}
        self.calls: list[tuple[str, str, str]] = []

    async def initialize(self) -> None: ...

    async def upsert_version(self, version: PromptVersion) -> None:
        self.versions[(version.name, version.version)] = version

    async def set_label(self, name: str, label: str, version: str) -> None:
        self.calls.append((name, label, version))
        self.labels[(name, label)] = version

    async def fetch_all(self):
        return list(self.versions.values()), dict(self.labels)


def _registry() -> PromptRegistry:
    reg = PromptRegistry()
    reg.register("greet", "Hello {{ name }}", version="1", labels={"production"})
    reg.register("greet", "Hi {{ name }}", version="2")
    return reg


class TestPromoteEffectsArePinned:
    """Characterization: auditing must not change what a promotion does."""

    def test_promote_moves_the_label_and_unknown_versions_still_raise(self):
        reg = _registry()
        reg.promote("greet", "2", "production")
        assert reg.get("greet", label="production").version == "2"
        assert reg.store.labels("greet") == {"production": "2"}
        with pytest.raises(PromptNotFoundError):
            reg.promote("greet", "99", "production")
        assert reg.store.labels("greet") == {"production": "2"}

    async def test_push_label_writes_backend_then_local_store(self):
        backend = FakeBackend()
        reg = _registry()
        syncer = PromptSynchronizer(registry=reg, backend=backend)

        await syncer.push_label("greet", "production", "2")

        assert backend.calls == [("greet", "production", "2")]
        assert reg.get("greet", label="production").version == "2"
        with pytest.raises(PromptNotFoundError):
            await syncer.push_label("greet", "production", "99")
        assert backend.calls == [("greet", "production", "2")]


class TestPromotionIsAudited:
    async def test_promote_records_previous_and_new_version(self, audit_sink):
        reg = _registry()

        reg.promote("greet", "2", "production")
        await flush_pending_audit_events()

        (event,) = audit_sink.events
        assert event.event_type is AuditEventType.SELF_MODIFY_APPLY
        assert event.resource == "prompt:greet"
        assert event.action == "prompt.promote"
        assert event.details["before"] == "1"
        assert event.details["after"] == "2"
        assert event.details["label"] == "production"
        assert event.details["reason"]

    async def test_the_actor_is_the_user_bound_to_the_request(self, audit_sink):
        reg = _registry()
        token = set_user_context("admin-1")
        try:
            reg.promote("greet", "2", "production")
            await flush_pending_audit_events()
        finally:
            reset_user_context(token)

        (event,) = audit_sink.events
        assert event.details["actor"] == "user:admin-1"
        assert event.user_id == "admin-1"

    async def test_an_explicit_actor_and_reason_are_recorded(self, audit_sink):
        reg = _registry()

        reg.promote(
            "greet",
            "2",
            "production",
            actor="system:release-job",
            reason="eval gate passed",
        )
        await flush_pending_audit_events()

        (event,) = audit_sink.events
        assert event.details["actor"] == "system:release-job"
        assert event.details["reason"] == "eval gate passed"

    async def test_the_first_promotion_has_no_before(self, audit_sink):
        reg = _registry()

        reg.promote("greet", "1", "canary")
        await flush_pending_audit_events()

        (event,) = audit_sink.events
        assert event.details["before"] is None
        assert event.details["after"] == "1"

    async def test_promoting_the_version_already_labelled_emits_nothing_but_still_sets_it(
        self, audit_sink, monkeypatch
    ):
        reg = _registry()
        writes: list[tuple[str, str, str]] = []
        real = reg.store.set_label
        monkeypatch.setattr(
            reg.store,
            "set_label",
            lambda name, label, version: (
                writes.append((name, label, version)),
                real(name, label, version),
            )[1],
        )

        reg.promote("greet", "1", "production")
        await flush_pending_audit_events()

        assert audit_sink.events == []
        assert writes == [("greet", "production", "1")]

    async def test_an_unknown_version_raises_and_emits_nothing(self, audit_sink):
        reg = _registry()

        with pytest.raises(PromptNotFoundError):
            reg.promote("greet", "99", "production")
        await flush_pending_audit_events()

        assert audit_sink.events == []


class TestSynchronizerPaths:
    async def test_push_label_emits_exactly_one_event(self, audit_sink):
        backend = FakeBackend()
        reg = _registry()
        syncer = PromptSynchronizer(registry=reg, backend=backend)

        await syncer.push_label("greet", "production", "2")
        await flush_pending_audit_events()

        (event,) = audit_sink.events
        assert (event.details["before"], event.details["after"]) == ("1", "2")

    async def test_refresh_emits_nothing(self, audit_sink):
        # A label imported from another replica was decided, and audited, there.
        backend = FakeBackend()
        backend.versions[("greet", "1")] = PromptVersion(
            name="greet", version="1", template="t"
        )
        backend.labels[("greet", "production")] = "1"
        syncer = PromptSynchronizer(registry=PromptRegistry(), backend=backend)

        await syncer.refresh()
        await flush_pending_audit_events()

        assert audit_sink.events == []

    async def test_a_failing_audit_never_blocks_the_promotion(self, monkeypatch):
        import baselith.core.prompts.registry as module

        def boom(*args, **kwargs):
            raise RuntimeError("audit unavailable")

        monkeypatch.setattr(module, "audit_self_modification", boom)
        reg = _registry()

        reg.promote("greet", "2", "production")

        assert reg.get("greet", label="production").version == "2"


class TestLabelsMovedByRegistering:
    """A version registered with labels moves them: that is a promotion too."""

    async def test_registering_a_labelled_version_over_a_label_in_use_is_audited(
        self, audit_sink
    ):
        reg = _registry()  # production -> 1

        reg.register("greet", "Hey {{ name }}", version="3", labels={"production"})
        await flush_pending_audit_events()

        (event,) = audit_sink.events
        assert event.action == "prompt.promote"
        assert (event.details["before"], event.details["after"]) == ("1", "3")
        assert event.details["label"] == "production"
        assert event.details["via"] == "register"
        assert reg.get("greet", label="production").version == "3"

    async def test_a_label_with_no_previous_target_is_not_a_change_of_decision(
        self, audit_sink
    ):
        reg = PromptRegistry()

        reg.register("greet", "Hello", version="1", labels={"production"})
        await flush_pending_audit_events()

        assert audit_sink.events == []

    async def test_registering_the_same_version_again_records_nothing(self, audit_sink):
        reg = _registry()

        reg.register("greet", "Hello {{ name }}", version="1", labels={"production"})
        await flush_pending_audit_events()

        assert audit_sink.events == []

    async def test_a_caller_that_audits_itself_can_opt_out(self, audit_sink):
        reg = _registry()

        reg.register(
            "greet",
            "Hey",
            version="3",
            labels={"production"},
            audit_label_moves=False,
        )
        await flush_pending_audit_events()

        assert audit_sink.events == []
        assert reg.get("greet", label="production").version == "3"

    async def test_push_version_with_labels_is_audited(self, audit_sink):
        backend = FakeBackend()
        reg = _registry()
        syncer = PromptSynchronizer(registry=reg, backend=backend)

        await syncer.push_version(
            PromptVersion(
                name="greet", version="4", template="Yo", labels={"production"}
            )
        )
        await flush_pending_audit_events()

        (event,) = audit_sink.events
        assert (event.details["before"], event.details["after"]) == ("1", "4")
        assert event.details["via"] == "push_version"

    async def test_the_prompt_tuner_landing_a_candidate_is_audited_once(
        self, audit_sink, monkeypatch
    ):
        from baselith.core.optimization.tune_gate import (
            CANDIDATE_LABEL,
            _register_candidate,
        )

        reg = PromptRegistry()
        monkeypatch.setattr(
            "baselith.core.prompts.registry.get_prompt_registry", lambda: reg
        )
        assert _register_candidate("greet", "first") == "1"
        assert _register_candidate("greet", "second") == "2"
        await flush_pending_audit_events()

        # The tuner's own gate records each landing; the label moving from 1 to
        # 2 underneath it is not a second record of the same decision.
        assert audit_sink.events == []
        assert reg.get("greet", label=CANDIDATE_LABEL).version == "2"
