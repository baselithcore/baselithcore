"""
Sentry Error Tracking Integration.

Initializes the Sentry SDK for capturing unhandled exceptions
and monitoring performance if a SENTRY_DSN is provided in the configuration.

**What leaves the process.** An agent's prompt, its tool arguments and results
travel through ordinary variables, exception messages and log lines, under names
no keyword list can know. So by default text is not searched for secrets, it is
withheld: an event carries where and what failed (exception class, file, line,
route, logger, levels, numbers, ids) and none of the free text around it. The
log of the deployment holds the rest. ``SENTRY_SEND_CONTENT=true`` sends the text
too, masked by the rules the log pipeline uses, which know credentials and e-mail
addresses and nothing else. The request body is sent in neither case.
"""

from __future__ import annotations

from typing import Any, Final

from pydantic import SecretStr

from baselith.core.config import get_app_config
from baselith.core.observability.logging import get_logger
from baselith.core.observability.redaction import (
    _key_is_sensitive,
    redact_text,
    redact_value,
)

logger = get_logger(__name__)

_REDACTED = "[REDACTED]"
#: What replaces text that is not sent, whatever it says.
_WITHHELD = "[WITHHELD]"

#: Request headers that describe the client's software, not its user.
_PLAIN_HEADERS: Final = frozenset(
    {"accept", "accept-encoding", "content-length", "content-type", "host"}
    | {"user-agent"}
)
#: Contexts the SDK fills with facts about the process.
_PROCESS_CONTEXTS: Final = frozenset({"device", "os", "profile", "runtime"})
#: The identifiers that place an event or a span in its trace.
_TRACE_FIELDS: Final = frozenset(
    {"dynamic_sampling_context", "op", "origin", "parent_span_id", "sampled"}
    | {"span_id", "status", "trace_id"}
)
#: Attributes of a span, a trace or a breadcrumb that name a place or an outcome.
#: Everything else (URLs, queries, cache keys, statements, messages) is dropped.
_PLAIN_ATTRIBUTES: Final = frozenset(
    {"code.file.path", "code.filepath", "code.function", "code.function.name"}
    | {"code.line.number", "code.lineno", "code.namespace", "db.operation"}
    | {"db.operation.name", "db.system", "db.system.name", "http.method"}
    | {"http.request.method", "http.response.status_code", "http.status_code"}
    | {"messaging.destination.name", "messaging.message.id", "method"}
    | {"sentry.environment", "sentry.op", "sentry.origin", "sentry.platform"}
    | {"sentry.release", "sentry.sdk.name", "sentry.sdk.version"}
    | {"sentry.segment.id", "sentry.segment.name.source"}
    | {"sentry.trace_lifecycle", "server.address", "server.port", "status_code"}
    | {"thread.id", "thread.name"}
)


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


def _values(section: Any) -> list[dict[str, Any]]:
    """The entries of an event section, which may be absent or ``{"values": [...]}``."""
    entries = section.get("values") if isinstance(section, dict) else section
    return [entry for entry in entries or [] if isinstance(entry, dict)]


def _frames(event: dict[str, Any]) -> list[dict[str, Any]]:
    """Every stack frame of the event, whichever section it sits in."""
    holders = [*_values(event.get("threads")), *_values(event.get("exception")), event]
    return [
        frame
        for holder in holders
        for frame in (holder.get("stacktrace") or {}).get("frames") or []
    ]


def _plain(attributes: Any) -> dict[str, Any]:
    """The attributes of ``attributes`` that hold no free text."""
    if not isinstance(attributes, dict):
        return {}
    return {k: v for k, v in attributes.items() if k in _PLAIN_ATTRIBUTES}


def _origin(event: dict[str, Any], hint: dict[str, Any]) -> str:
    """Where a log record was written: what stands in for its text."""
    record = hint.get("log_record")
    if record is None:
        return _WITHHELD
    return f"{event.get('logger', '')} ({record.filename}:{record.lineno})"


def _withhold_request(request: dict[str, Any]) -> dict[str, Any]:
    kept = {k: v for k, v in request.items() if k == "method"}
    headers = request.get("headers")
    if isinstance(headers, dict):
        kept["headers"] = {
            k: v if str(k).lower() in _PLAIN_HEADERS else _WITHHELD
            for k, v in headers.items()
        }
    return kept


def _withhold_contexts(contexts: dict[str, Any]) -> dict[str, Any]:
    kept = {k: v for k, v in contexts.items() if k in _PROCESS_CONTEXTS}
    trace = contexts.get("trace")
    if isinstance(trace, dict):
        kept["trace"] = {k: v for k, v in trace.items() if k in _TRACE_FIELDS}
        kept["trace"]["data"] = _plain(trace.get("data"))
    return kept


def _before_send(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any]:
    """Withhold the text of an event or a transaction; keep what locates it.

    The default. Each section is rebuilt from what is known to be harmless, so a
    field a later SDK adds to one of them stays home until it is listed here.
    """
    for frame in _frames(event):
        frame.pop("vars", None)
    for exc in _values(event.get("exception")):
        if exc.get("value"):
            exc["value"] = _WITHHELD
    event.pop("user", None)
    if "logentry" in event or "message" in event:
        event.pop("message", None)
        event["logentry"] = {"message": _origin(event, hint)}
    if isinstance(event.get("request"), dict):
        event["request"] = _withhold_request(event["request"])
    if isinstance(event.get("contexts"), dict):
        event["contexts"] = _withhold_contexts(event["contexts"])
    if isinstance(event.get("extra"), dict):
        event["extra"] = {
            k: v if v is None or isinstance(v, bool | int | float) else _WITHHELD
            for k, v in event["extra"].items()
        }
    if "breadcrumbs" in event:
        event["breadcrumbs"] = {
            "values": [
                {k: c[k] for k in ("type", "category", "level", "timestamp") if k in c}
                | {"data": _plain(c.get("data"))}
                for c in _values(event["breadcrumbs"])
            ]
        }
    for span in _values(event.get("spans")):
        span.pop("description", None)
        for field in ("data", "tags"):
            if field in span:
                span[field] = _plain(span[field])
    # Before a route is matched the transaction is named after the raw path.
    if (event.get("transaction_info") or {}).get("source") == "url":
        event["transaction"] = _WITHHELD
    if event.get("tags"):  # set on purpose, by name: masked, not withheld
        event["tags"] = redact_value(event["tags"])
    return event


def _before_send_content(
    event: dict[str, Any], _hint: dict[str, Any]
) -> dict[str, Any]:
    """Mask credentials and e-mail addresses in an event that keeps its text."""
    for frame in _frames(event):
        _scrub_locals(frame.get("vars"))
        if "vars" in frame:
            frame["vars"] = redact_value(frame["vars"])
    for exc in _values(event.get("exception")):
        if isinstance(exc.get("value"), str):
            exc["value"] = redact_text(exc["value"])
    if isinstance(event.get("request"), dict):
        event["request"].pop("data", None)
    for section in (
        "breadcrumbs",
        "contexts",
        "extra",
        "logentry",
        "message",
        "request",
        "spans",
        "tags",
        "transaction",
    ):
        if section in event:
            event[section] = redact_value(event[section])
    return event


def _before_send_span(span: dict[str, Any], _hint: dict[str, Any]) -> dict[str, Any]:
    """:func:`_before_send` for a span sent on its own (sentry-sdk 3).

    Only its name and its attributes can change. A root span keeps its name, a
    route or a job function; a child is named after its operation.
    """
    attributes = _plain(span.get("attributes"))
    routed = attributes.get("sentry.segment.name.source") not in (None, "url")
    if not (span.get("is_segment") and routed):
        span["name"] = attributes.get("sentry.op") or _WITHHELD
    span["attributes"] = attributes
    return span


def _before_send_span_content(
    span: dict[str, Any], _hint: dict[str, Any]
) -> dict[str, Any]:
    """:func:`_before_send_content` for a span sent on its own (sentry-sdk 3)."""
    span["name"] = redact_text(str(span.get("name") or ""))
    span["attributes"] = redact_value(span.get("attributes") or {})
    return span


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
    "http_bodies": [],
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


def _version_options(
    version: str, profiles_sample_rate: float, send_content: bool = False
) -> dict[str, Any]:
    """The privacy and profiling options, as the installed SDK names them.

    sentry-sdk 3 removed ``send_default_pii`` and ``profiles_sample_rate`` and
    raises ``TypeError`` on an option it does not know, which left error
    tracking off. There the rate is drawn once per process instead of once per
    transaction, and the chosen processes profile while a trace is open.
    """
    if int(version.split(".")[0]) < 3:
        return {
            "send_default_pii": False,
            "include_local_variables": send_content,
            "profiles_sample_rate": profiles_sample_rate,
            "before_send_transaction": (
                _before_send_content if send_content else _before_send
            ),
        }
    options: dict[str, Any] = {
        "data_collection": {**_DATA_COLLECTION, "stack_frame_variables": send_content},
        # Spans leave one by one, and log lines leave by default: those stay in
        # the deployment's own log pipeline, as they did with sentry-sdk 2.
        "before_send_span": (
            _before_send_span_content if send_content else _before_send_span
        ),
        "before_send_log": lambda _log, _hint: None,
    }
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
            send_content = getattr(config, "sentry_send_content", False) is True
            options = _version_options(
                sentry_sdk.VERSION,
                getattr(config, "sentry_profiles_sample_rate", 0.0),
                send_content,
            )
            sentry_sdk.init(
                dsn=dsn_value,
                traces_sample_rate=getattr(config, "sentry_traces_sample_rate", 0.1),
                before_send=_before_send_content if send_content else _before_send,  # type: ignore[arg-type]
                max_request_body_size="never",
                **options,
            )
            logger.info("Sentry SDK initialized successfully for error tracking.")
        except Exception as e:
            logger.error(f"Failed to initialize Sentry SDK: {e}", exc_info=True)
    else:
        logger.debug("SENTRY_DSN not configured. Sentry tracking is disabled.")
