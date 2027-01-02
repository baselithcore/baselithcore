"""Plugin configuration validation against declared JSON Schemas.

A plugin may expose a JSON Schema from :meth:`Plugin.get_config_schema`. When it
does, the loader validates the user-supplied config against that schema *before*
calling :meth:`Plugin.initialize`, giving plugin authors early, precise feedback
instead of an opaque failure deep inside initialization.

Behaviour mirrors the signing/compat posture and **fails closed**: validation
always runs, and a config that violates its declared schema skips the plugin.
The manifest's schema is the author's statement of what is safe to run, so
ignoring it and initializing anyway was never a defensible default. Set
``BASELITH_ENFORCE_PLUGIN_CONFIG=false`` (or ``0``/``no``/``off``) to downgrade
the refusal to a warning while a manifest is corrected — that one variable is
the whole switch. A plugin that declares no schema (the default empty dict) is
always a no-op, so existing plugins are unaffected.
"""

from __future__ import annotations

from typing import Any

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

#: Validators whose message names keys only. The others quote the rejected
#: value, which may be a credential.
_KEY_ONLY_VALIDATORS = frozenset({"required", "additionalProperties", "dependencies"})


def _describe(error: Any) -> str:
    """Say what a ``jsonschema`` error violates, without the value it rejects."""
    if error.validator in _KEY_ONLY_VALIDATORS:
        return str(error.message)
    expected = repr(error.validator_value)
    if len(expected) > 200:
        return f"does not satisfy '{error.validator}'"
    return f"does not satisfy '{error.validator}' ({expected})"


def is_config_enforcement_enabled() -> bool:
    """Whether an invalid plugin config blocks loading.

    True unless ``BASELITH_ENFORCE_PLUGIN_CONFIG`` is explicitly set to a falsey
    value (``0``/``false``/``no``/``off``).

    This used to read the *same* variable the opposite way — "did the operator
    turn enforcement on?" — so it answered ``False`` on an unset environment
    while :func:`baselith.core.plugins.load_gates.is_config_gate_enforced` answered
    ``True``. Two functions disagreeing about one variable is a question with no
    correct answer for anyone reading the code or the logs, so both now return
    this, the fail-closed reading; the gate function is kept as an alias for its
    existing callers.

    Returns:
        True unless the environment explicitly disables enforcement.
    """
    from baselith.core.utils.env_flags import env_bool

    return env_bool("BASELITH_ENFORCE_PLUGIN_CONFIG", True)


def validate_plugin_config(
    schema: dict[str, Any] | None,
    config: dict[str, Any] | None,
) -> list[str]:
    """Validate a plugin config against its JSON Schema.

    Pure inspection — never raises; the caller decides whether to warn or skip
    based on :func:`is_config_enforcement_enabled`. The problems name the
    config field and the rule it breaks, never the value: they reach the log and
    the plugin admin API, and the field may hold a credential.

    Args:
        schema: JSON Schema from ``Plugin.get_config_schema()``. An empty or
            falsy schema means "no contract declared" and yields no problems.
        config: The configuration dict to validate.

    Returns:
        A list of human-readable validation problems; empty when valid (or when
        no schema is declared).
    """
    if not schema:
        return []

    try:
        from jsonschema import Draft7Validator
        from jsonschema.exceptions import SchemaError
    except ImportError:
        logger.warning(
            "jsonschema not installed; skipping plugin config validation. "
            "Install the core dependencies to enable schema enforcement."
        )
        return []

    try:
        Draft7Validator.check_schema(schema)
    except SchemaError as exc:
        return [f"invalid config schema declared by plugin: {exc.message}"]

    validator = Draft7Validator(schema)

    problems: list[str] = []
    for error in sorted(validator.iter_errors(config or {}), key=str):
        location = "/".join(str(p) for p in error.absolute_path) or "<root>"
        problems.append(f"config at '{location}': {_describe(error)}")
    return problems
