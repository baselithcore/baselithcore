"""What every BaselithCore process sets up before it does any work.

The API and the queue worker are two processes of one deployment: what an operator
switched on (the durable audit trail, tracing, error tracking, a compliance
profile) has to hold in both. Each piece is here once, and both call it.

Nothing here opens a connection to a database or to Redis. The worker forks a
process per job, and a connection must not cross a fork; see
:mod:`baselith.core.bootstrap.worker` for which piece it runs on which side.
"""

from __future__ import annotations

from typing import Any

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "check_compliance_profile",
    "check_configuration",
    "drain_orchestrator",
    "start_error_tracking",
    "start_telemetry",
    "warn_deprecated_settings",
]


def check_configuration() -> None:
    """Say what is wrong or outdated in the settings, and apply deterministic mode."""
    from baselith.core.config.drift import warn_on_suspected_typos
    from baselith.core.lifecycle.deterministic import apply_deterministic_mode

    # Settings classes ignore unknown variables, so a misspelled one costs a
    # silent default. Say it once here instead of letting it be hunted later.
    warn_on_suspected_typos()
    warn_deprecated_settings()
    # CORE_DETERMINISTIC_MODE: seed the RNGs once, before anything samples.
    apply_deterministic_mode()


def warn_deprecated_settings() -> None:
    """Name each deprecated setting this deployment sets, and what replaces it."""
    from baselith.core.config import get_app_config
    from baselith.core.config.orchestration import get_orchestration_config

    agent_cap = get_app_config().agent_max_tokens
    if agent_cap is not None:
        logger.warning(
            "deprecated_setting",
            setting="AGENT_MAX_TOKENS (LLM_BUDGET_MAX_TOKENS)",
            value=agent_cap,
            use_instead="ORCHESTRATOR_LOOP_MAX_TOKENS",
            loop_cap=get_orchestration_config().loop_max_tokens,
            removed_in="2.0",
            effect="the lower of the two caps stops a request",
        )


def check_compliance_profile() -> Any | None:
    """Check the declared regulatory posture against the running configuration.

    Reports every gap (or refuses to start, with
    ``BASELITH_COMPLIANCE_PROFILE_STRICT``) but never flips a setting on by
    itself; see :mod:`baselith.core.compliance.profile`. No-op unless
    ``BASELITH_COMPLIANCE_PROFILE`` names a profile.

    Returns:
        The profile report, or ``None`` when there is none.

    Raises:
        ComplianceProfileError: Strict mode, and the configuration has a gap.
    """
    from baselith.core.compliance.profile import (
        ComplianceProfileError,
        enforce_profile,
    )

    try:
        return enforce_profile()
    except ComplianceProfileError:
        raise
    except Exception as exc:  # anything else must not block a start
        logger.warning("Compliance profile check skipped: %s", exc)
        return None


def start_telemetry(app: Any = None, *, instance_id: str | None = None) -> bool:
    """Install the OpenTelemetry providers when ``TELEMETRY_ENABLED`` says so.

    Idempotent and never fatal.

    Args:
        app: The FastAPI application to instrument, in the process that has one.
        instance_id: The ``service.instance.id`` to report; this host and process
            by default.

    Returns:
        Whether telemetry is active.
    """
    from baselith.core.config import get_app_config

    config = get_app_config()
    if not getattr(config, "telemetry_enabled", False):
        logger.info("📊 OpenTelemetry disabled by configuration")
        return False
    try:
        from baselith.core.observability.otel import setup_telemetry

        active = setup_telemetry(
            service_name="baselith-core",
            otlp_endpoint=getattr(config, "telemetry_otel_endpoint", None),
            app=app,
            instance_id=instance_id,
        )
    except Exception as exc:
        logger.warning("📊 OpenTelemetry initialization skipped: %s", exc)
        return False
    logger.info(
        "📊 OpenTelemetry initialized"
        if active
        else "📊 OpenTelemetry inactive (SDK unavailable)"
    )
    return bool(active)


def start_error_tracking() -> None:
    """Start Sentry when a DSN is configured."""
    try:
        from baselith.core.observability.sentry import init_sentry

        init_sentry()
    except ImportError:
        logger.warning("📊 Sentry initialization skipped: module not found.")


async def drain_orchestrator() -> None:
    """Let the chat orchestrator finish its background memory writes.

    Call it before the storage pools close: a write still in flight when the
    Postgres/Redis pools go away fails with a closed-pool error and the turn's
    memory is lost. Reads the module global rather than ``get_chat_service()``
    so a process that never served a chat does not build one just to close it.
    """
    try:
        from baselith.core.chat import service as chat_service_module

        chat_service = chat_service_module._chat_service
        orchestrator = getattr(chat_service, "_agent", None)
        aclose = getattr(orchestrator, "aclose", None)
        if aclose is not None:
            await aclose()
    except Exception as exc:
        logger.warning("orchestrator_drain_failed: %s", exc)
    try:
        from baselith.core.config.memory import get_user_memory_config

        if get_user_memory_config().enabled:
            from baselith.core.services.user_memory.background import drain_learning

            await drain_learning(timeout=5.0)
    except Exception as exc:
        logger.warning("user_memory_drain_failed: %s", exc)
