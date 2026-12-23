"""Regulatory and retention subsystems brought up by the FastAPI lifespan.

The durable audit trail, the compliance-profile check, the consent and chat-memory
DSR providers and the retention scheduler. Each step is individually opt-in and
no-ops when its flag is unset. Re-exported from
:mod:`baselith.core.api.startup_checks`, where the lifespan imports them.
"""

from __future__ import annotations

from typing import Any

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)


def start_retention_scheduler(app: Any) -> None:
    """Start the background retention sweep when configured (Art. 5(1)(e)).

    Opt-in on either of two independent switches: the personal-data horizon
    (``PRIVACY_ENABLED`` and ``PRIVACY_RETENTION_DAYS > 0``) and the runtime-state
    horizons (any ``RETENTION_*_DAYS > 0``, see
    :mod:`baselith.core.config.retention`), or on ``USER_MEMORY_ENABLED``, whose
    memories always expire. One scheduler serves them all.
    Stores the scheduler on ``app.state.retention_scheduler`` (``None`` when not
    started) so :func:`stop_retention_scheduler` can tear it down. Always logs a
    WARNING that names the runtime tables nothing trims while their horizon is
    off. Best-effort — a failure here must never block startup.
    """
    app.state.retention_scheduler = None
    try:
        from baselith.core.config.memory import get_user_memory_config
        from baselith.core.config.privacy import get_privacy_config
        from baselith.core.config.retention import get_retention_config
        from baselith.core.privacy.runtime_retention import warn_unbounded_growth

        privacy = get_privacy_config()
        runtime = get_retention_config()
        warn_unbounded_growth(runtime)
        privacy_on = privacy.enabled and privacy.retention_days > 0
        # A memory learned from a conversation always expires, so the sweep runs
        # wherever the feature does.
        runtime_on = runtime.enabled or get_user_memory_config().enabled
        if not (privacy_on or runtime_on):
            return

        from baselith.core.privacy.scheduler import RetentionScheduler

        scheduler = RetentionScheduler(
            privacy.retention_days * 86400 if privacy_on else 0,
            runtime=runtime_on,
        )
        scheduler.start()
        app.state.retention_scheduler = scheduler
        logger.info(
            "🗓️ Retention scheduler started (privacy horizon=%dd, runtime=%s).",
            privacy.retention_days if privacy_on else 0,
            runtime_on,
        )
    except Exception as exc:
        logger.warning("Retention scheduler setup failed: %s", exc)


async def stop_retention_scheduler(app: Any) -> None:
    """Stop the retention scheduler if one was started. Best-effort."""
    scheduler = getattr(app.state, "retention_scheduler", None)
    if scheduler is None:
        return
    try:
        await scheduler.stop()
    except Exception as exc:
        logger.warning("Retention scheduler shutdown failed: %s", exc)


def check_compliance_profile(app: Any) -> None:
    """Check the declared regulatory posture against the running configuration.

    Reports every gap (or fails startup when
    ``BASELITH_COMPLIANCE_PROFILE_STRICT`` is set) but never flips a setting on
    by itself — see :mod:`baselith.core.compliance.profile`. No-op unless
    ``BASELITH_COMPLIANCE_PROFILE`` names a profile.
    """
    app.state.compliance_profile = None
    try:
        from baselith.core.compliance.profile import enforce_profile

        app.state.compliance_profile = enforce_profile()
    except Exception as exc:
        # A strict-mode violation must stop startup; anything else is
        # best-effort and must not block it.
        if type(exc).__name__ == "ComplianceProfileError":
            raise
        logger.warning("Compliance profile check skipped: %s", exc)


def register_consent_provider() -> None:
    """Attach the Art. 7 consent log to the data-subject registry.

    Consent records *are* personal data. Without this registration a
    subject-access export (Art. 15/20) or an erasure (Art. 17) would silently
    omit them — the request would look complete while leaving a store
    untouched, which is the failure mode the DSR framework exists to prevent.

    Opt-in with the rest of the privacy subsystem (``PRIVACY_ENABLED``).
    Idempotent because the registry is keyed by provider name: a second call
    replaces the entry with the *current* consent service rather than leaving a
    stale one behind after a reconfiguration. Best-effort — a failure here must
    never block startup.
    """
    try:
        from baselith.core.config.privacy import get_privacy_config

        if not get_privacy_config().enabled:
            return

        from baselith.core.privacy import get_consent_service, register_data_provider

        register_data_provider(get_consent_service())
        logger.info("🔏 Consent log registered as a DSR provider (GDPR Art. 7).")
    except Exception as exc:
        logger.warning("Consent DSR provider registration failed: %s", exc)


def register_memory_provider() -> None:
    """Attach the long-term chat memory to the data-subject registry.

    With ``CHAT_LONG_TERM_MEMORY_ENABLED`` every exchange of an authenticated
    caller is persisted in the ``agent_memory`` collection. Without this
    registration an access or erasure request would report a complete result
    while that log stayed in the vector store.

    Opt-in with the rest of the privacy subsystem (``PRIVACY_ENABLED``) and only
    while memory persistence is on (``MEMORY_PERSISTENCE_ENABLED``): with it off
    nothing is written to the vector store, which a deployment may not even
    run. The provider resolves the vector service on first use, so this builds
    no client. Idempotent (the registry replaces by name). Best-effort -- a
    failure here must never block startup.
    """
    try:
        from baselith.core.config.privacy import get_privacy_config

        if not get_privacy_config().enabled:
            return

        from baselith.core.config.memory import get_memory_runtime_config

        if not get_memory_runtime_config().persistence_enabled:
            return

        from baselith.core.privacy import register_data_provider
        from baselith.core.privacy.memory_provider import AgentMemoryDataProvider

        register_data_provider(AgentMemoryDataProvider())
        logger.info("🔏 Chat memory registered as a DSR provider (GDPR Art. 15/17).")
    except Exception as exc:
        logger.warning("Memory DSR provider registration failed: %s", exc)


def register_user_memory_provider() -> None:
    """Attach the facts users stated about themselves to the data-subject registry.

    Opt-in with the rest of the privacy subsystem (``PRIVACY_ENABLED``), and
    wherever there can be rows: while the feature is on, or on Postgres, where
    they outlive it. Best-effort -- a failure here must never block startup.
    """
    try:
        from baselith.core.config.memory import get_user_memory_config
        from baselith.core.config.privacy import get_privacy_config
        from baselith.core.config.storage import get_storage_config

        if not get_privacy_config().enabled:
            return
        if not (
            get_user_memory_config().enabled or get_storage_config().postgres_enabled
        ):
            return

        from baselith.core.privacy import register_data_provider
        from baselith.core.services.user_memory.provider import UserMemoryDataProvider

        register_data_provider(UserMemoryDataProvider())
        logger.info("🔏 User memories registered as a DSR provider (GDPR Art. 15/17).")
    except Exception as exc:
        logger.warning("User memory DSR provider registration failed: %s", exc)


def start_regulatory_subsystems(app: Any) -> None:
    """Bring up the regulatory subsystems, in the order they depend on.

    1. the durable audit trail — first, so every later startup step is already
       covered by it (AI Act Art. 12/19, NIS2 Art. 21(2)(b), GDPR Art. 5(2));
    2. the compliance-profile check, which may fail startup in strict mode;
    3. the consent log, the long-term chat memory and the user memories, attached
       to the DSR registry so Art. 15/17 requests actually reach them.

    Each step is individually opt-in and no-ops when its flag is unset.
    """
    from baselith.core.observability.audit_setup import start_audit_trail

    start_audit_trail(app)
    check_compliance_profile(app)
    register_consent_provider()
    register_memory_provider()
    register_user_memory_provider()


async def stop_regulatory_subsystems(app: Any) -> None:
    """Tear the regulatory subsystems down, in reverse order. Best-effort."""
    from baselith.core.observability.audit_setup import stop_audit_trail

    await stop_audit_trail(app)


__all__ = [
    "check_compliance_profile",
    "register_consent_provider",
    "register_memory_provider",
    "register_user_memory_provider",
    "start_regulatory_subsystems",
    "start_retention_scheduler",
    "stop_regulatory_subsystems",
    "stop_retention_scheduler",
]
