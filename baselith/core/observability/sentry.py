"""
Sentry Error Tracking Integration.

Initializes the Sentry SDK for capturing unhandled exceptions
and monitoring performance if a SENTRY_DSN is provided in the configuration.
"""

from __future__ import annotations

from typing import Any, Final

from pydantic import SecretStr

from baselith.core.config import get_app_config
from baselith.core.observability.logging import get_logger
from baselith.core.observability.redaction import _key_is_sensitive

logger = get_logger(__name__)

_REDACTED = "[REDACTED]"


def _scrub_mapping(payload: Any) -> None:
    """In-place scrub of dict-like payloads. Replaces values with ``[REDACTED]``.

    A key is sensitive by the same rule log redaction applies to structured
    fields (:func:`baselith.core.observability.redaction._key_is_sensitive`), so a
    credential name masked in the logs is masked in Sentry too.
    """
    if not isinstance(payload, dict):
        return
    for key, value in list(payload.items()):
        if isinstance(key, str) and _key_is_sensitive(key):
            payload[key] = _REDACTED
        elif isinstance(value, dict):
            _scrub_mapping(value)
        elif isinstance(value, list):
            for item in value:
                _scrub_mapping(item)


def _scrub_locals(payload: Any) -> None:
    """Scrub one frame's local variables, in place.

    The key rule of :func:`_scrub_mapping`, plus one that only makes sense for
    locals: a variable that holds outgoing headers is replaced whole. A header
    is named by whoever runs the gateway in front of the model, so its name
    says nothing about whether its value is a credential, and the frame that
    builds a provider request is exactly the one an upstream failure captures.
    Request headers of the inbound call are not touched by this: they are
    scrubbed name by name, and stay readable.
    """
    if not isinstance(payload, dict):
        return
    for key, value in list(payload.items()):
        if isinstance(key, str) and "header" in key.lower():
            payload[key] = _REDACTED
        elif isinstance(value, dict):
            _scrub_locals(value)
        elif isinstance(value, list):
            for item in value:
                _scrub_locals(item)
    _scrub_mapping(payload)


def _before_send(event: dict[str, Any], _hint: dict[str, Any]) -> dict[str, Any]:
    """Strip credentials/tokens from the event before transmission to Sentry."""
    request = event.get("request")
    if isinstance(request, dict):
        _scrub_mapping(request.get("headers"))
        _scrub_mapping(request.get("cookies"))
        _scrub_mapping(request.get("data"))
        _scrub_mapping(request.get("query_string"))

    contexts = event.get("contexts")
    if isinstance(contexts, dict):
        _scrub_mapping(contexts)

    extra = event.get("extra")
    if isinstance(extra, dict):
        _scrub_mapping(extra)

    for thread in event.get("threads", {}).get("values", []) or []:
        for frame in thread.get("stacktrace", {}).get("frames", []) or []:
            _scrub_locals(frame.get("vars"))

    for exc in event.get("exception", {}).get("values", []) or []:
        for frame in exc.get("stacktrace", {}).get("frames", []) or []:
            _scrub_locals(frame.get("vars"))

    return event


#: Integrations Sentry enables by itself whenever the package is importable.
#: Enabling one imports the SDK it patches, so error tracking used to load the
#: OpenAI and Anthropic clients (~2 400 modules, ~90 MiB) on a deployment that
#: uses neither. Model calls are traced by the framework's own telemetry.
_LLM_INTEGRATIONS: Final = frozenset(
    {
        "anthropic",
        "cohere",
        "google_genai",
        "huggingface_hub",
        "langchain",
        "langgraph",
        "openai",
        "openai_agents",
        "pydantic_ai",
    }
)

#: What ``send_default_pii=False`` meant, spelled out for sentry-sdk 3, which
#: replaced it with one switch per category and collects most of them unless
#: told not to. The scrubber runs on what is left, as before.
_DATA_COLLECTION: Final[dict[str, Any]] = {
    "user_info": False,
    "cookies": {"mode": "off"},
    # The SDK masks credentials by itself; client addresses are the rest of
    # what sentry-sdk 2 withheld.
    "http_headers": {
        "request": {"mode": "denylist", "terms": ["forwarded", "real-ip"]}
    },
    "http_bodies": ["incoming_request"],
    "graphql": {"document": False, "variables": False},
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    "database_query_data": False,
    "queues": False,
}


def _skip_llm_integrations() -> None:
    """Take the LLM SDKs off the list of integrations Sentry enables by itself.

    ``disabled_integrations`` cannot do this: it wants the integration classes,
    and importing one imports the SDK. The list is private, so its absence is
    tolerated: the integrations then load as they did, and Sentry still starts.
    """
    try:
        from sentry_sdk.integrations import _AUTO_ENABLING_INTEGRATIONS as enabled

        enabled[:] = [
            path for path in enabled if path.split(".")[2] not in _LLM_INTEGRATIONS
        ]
    except (ImportError, IndexError, TypeError) as exc:
        logger.debug("Sentry's LLM integrations stay enabled: %s", exc)


def _version_options(version: str, profiles_sample_rate: float) -> dict[str, Any]:
    """The privacy and profiling options, as the installed SDK names them.

    sentry-sdk 3 removed ``send_default_pii`` and ``profiles_sample_rate`` and
    raises ``TypeError`` on an option it does not know, which left error
    tracking off. There the rate is drawn once per process instead of once per
    transaction, and the chosen processes profile while a trace is open.
    """
    if int(version.split(".")[0]) < 3:
        return {
            "send_default_pii": False,
            "profiles_sample_rate": profiles_sample_rate,
        }
    options: dict[str, Any] = {"data_collection": _DATA_COLLECTION}
    if profiles_sample_rate > 0:
        options["profile_session_sample_rate"] = profiles_sample_rate
        options["profile_lifecycle"] = "trace"
    return options


def init_sentry() -> None:
    """
    Initialize Sentry SDK for error and performance tracking.
    This should be called early in the application startup phase.
    """
    config = get_app_config()

    sentry_dsn = getattr(config, "sentry_dsn", None)
    # sentry_dsn is a SecretStr (or None); unwrap only at the SDK boundary.
    dsn_value = (
        sentry_dsn.get_secret_value()
        if isinstance(sentry_dsn, SecretStr)
        else sentry_dsn
    )

    if dsn_value:
        # Imported only here: with no DSN the SDK (~36 ms, ~9 MB per process)
        # is never needed, so a deployment that does not use Sentry never pays.
        try:
            import sentry_sdk
        except ImportError:
            logger.warning(
                "SENTRY_DSN is set but the sentry-sdk package is not installed; "
                "error tracking is disabled."
            )
            return
        try:
            _skip_llm_integrations()
            options = _version_options(
                sentry_sdk.VERSION,
                getattr(config, "sentry_profiles_sample_rate", 0.0),
            )
            sentry_sdk.init(
                dsn=dsn_value,
                traces_sample_rate=getattr(config, "sentry_traces_sample_rate", 0.1),
                before_send=_before_send,  # type: ignore[arg-type]
                **options,
            )
            logger.info("Sentry SDK initialized successfully for error tracking.")
        except Exception as e:
            logger.error(f"Failed to initialize Sentry SDK: {e}", exc_info=True)
    else:
        logger.debug("SENTRY_DSN not configured. Sentry tracking is disabled.")
