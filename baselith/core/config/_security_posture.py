"""Startup posture checks for :class:`baselith.core.config.security.SecurityConfig`.

Split out of ``security.py`` for the module size cap, on the same seam as
:mod:`baselith.core.config._security_parsers`: the settings class keeps its declarations
and the cross-field derivations that need the whole model, while the checks
that merely *read* a finished model and decide whether to refuse or warn live
here — pure, and testable without building a settings object from an
environment.

The split between raising and warning is deliberate and load-bearing. A missing
or too-short ``SECRET_KEY``, a default admin password, or a wildcard CORS origin
alongside admin credentials are refusals: each one makes the deployment
exploitable in a way no operator would choose knowingly. A short API key is a
warning: existing deployments and test fixtures carry them, and locking them out
at import time is worse than telling the operator to rotate.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import TYPE_CHECKING

from baselith.core.utils.runtime_env import is_production_env

if TYPE_CHECKING:
    from baselith.core.config.security import SecurityConfig

logger = logging.getLogger(__name__)

#: Minimum length for an API key, below which the SHA-256 hashing in
#: ``baselith/core/auth/api_keys.py`` stops being sound (it assumes a high-entropy
#: random token, not a memorable string).
MIN_API_ENTROPY_CHARS = 32

#: Shortest plaintext ``ADMIN_PASS`` production accepts when no
#: ``ADMIN_PASS_HASHED`` governs. The plaintext path compares the candidate
#: as-is, with no KDF and no per-guess cost, so the length is the only defence.
MIN_PLAINTEXT_ADMIN_PASS_CHARS = 16

#: Values the operator-facing templates (``.env.example``, ``configs/``) ship in
#: place of a credential. A real secret is never one of these.
_PLACEHOLDER_VALUES = frozenset(
    {"__change_me__", "changeme", "change_me", "todo", "dummy"}
)


def is_template_placeholder(value: object) -> bool:
    """Whether ``value`` is a template placeholder rather than a credential.

    Blank is *not* a placeholder here: an unset credential is a different
    state, handled by the fields that require one.

    Args:
        value: A string or a ``SecretStr``.

    Returns:
        True for the shipped ``__CHANGE_ME…__`` tokens and the usual
        ``changeme`` family, compared case-insensitively.
    """
    if hasattr(value, "get_secret_value"):
        value = value.get_secret_value()
    normalized = str(value or "").strip().lower()
    if not normalized:
        return False
    return normalized in _PLACEHOLDER_VALUES or normalized.startswith("__change_me")


def _credential_fields(config: SecurityConfig) -> Iterator[tuple[str, object]]:
    """Every credential-bearing setting of ``config`` as ``(setting, secret)``.

    Only the setting name is ever reported, never a value or an index.
    """
    for name in (
        "secret_key",
        "jwt_keys",
        "jwt_signing_key",
        "metrics_password",
        "admin_pass",
        "admin_pass_hashed",
    ):
        secret = getattr(config, name, None)
        if secret is not None:
            yield name.upper(), secret
    for name in ("api_keys_user", "api_keys_admin", "api_keys_job", "api_keys_scoped"):
        for secret in getattr(config, name, None) or ():
            yield name.upper(), secret
    for secret in (getattr(config, "data_encryption_keys", None) or {}).values():
        yield "DATA_ENCRYPTION_KEYS", secret


def check_template_placeholders(config: SecurityConfig) -> None:
    """Refuse (production) or warn (elsewhere) about unedited template values.

    ``cp .env.example .env`` leaves ``SECRET_KEY`` (47 characters, so past the
    length floor), ``API_KEYS_ADMIN`` and ``ADMIN_PASS`` as well-known strings:
    an unedited template would otherwise be a working admin credential and a
    publicly known signing key. Outside production the quickstart is allowed to
    run on them, loudly.

    Also called by the app factory the moment it arms the assumed-production
    posture (auth enforced, ``APP_ENV`` never declared): the config was built
    while the environment still read as development, so the first call only
    warned.

    Args:
        config: A built :class:`~baselith.core.config.security.SecurityConfig`.

    Raises:
        ValueError: A credential is a template placeholder and the runtime
            environment is production.
    """
    found = sorted(
        {
            name
            for name, secret in _credential_fields(config)
            if is_template_placeholder(secret)
        }
    )
    if not found:
        return
    if is_production_env():
        raise ValueError(
            "SECURITY: "
            + ", ".join(found)
            + " still hold the template placeholder. Generate real values "
            '(python -c "import secrets; print(secrets.token_urlsafe(48))") '
            "before running in production."
        )
    logger.warning(
        "SECURITY: %s still hold the template placeholder; acceptable for local "
        "development only. Production refuses to start with them.",
        ", ".join(found),
    )


def check_admin_password_posture(config: SecurityConfig) -> None:
    """Refuse (production) a short plaintext ``ADMIN_PASS``; flag any plaintext one.

    ``ADMIN_PASS`` is compared as plaintext, with no KDF, while
    ``ADMIN_PASS_HASHED`` (Argon2id or PBKDF2-SHA256) costs an attacker the
    derivation per guess. When a hash is set it governs and ``ADMIN_PASS`` is
    never consulted, so nothing is checked. Without one, in production:

    * shorter than :data:`MIN_PLAINTEXT_ADMIN_PASS_CHARS`: refuse to start;
    * at least that long: start, and log one ERROR recommending the hash.

    Outside production nothing changes, so the quickstart keeps its short
    password. The values are never logged or put in the message.

    Args:
        config: A built :class:`~baselith.core.config.security.SecurityConfig`.

    Raises:
        ValueError: Production, a plaintext password shorter than the floor,
            and no ``ADMIN_PASS_HASHED``.
    """
    # ``getattr``: the app factory calls this with whatever security config it
    # was given, and legacy test doubles carry only part of the namespace.
    admin_pass = getattr(config, "admin_pass", None)
    if not admin_pass or getattr(config, "admin_pass_hashed", None):
        return
    if not is_production_env():
        return
    if len(admin_pass.get_secret_value()) < MIN_PLAINTEXT_ADMIN_PASS_CHARS:
        raise ValueError(
            "SECURITY: ADMIN_PASS is a plaintext password shorter than "
            f"{MIN_PLAINTEXT_ADMIN_PASS_CHARS} characters, which production "
            "refuses: it is compared without a key-derivation function. Set "
            'ADMIN_PASS_HASHED instead (Argon2id: python -c "from argon2 import '
            'PasswordHasher; print(PasswordHasher().hash(input()))"), or use a '
            f"password of at least {MIN_PLAINTEXT_ADMIN_PASS_CHARS} characters."
        )
    logger.error(
        "SECURITY: ADMIN_PASS is a plaintext password: it sits in the "
        "environment in the clear and is compared without a key-derivation "
        "function. Set ADMIN_PASS_HASHED (Argon2id) and remove ADMIN_PASS."
    )


def _check_jwt_ring(config: SecurityConfig) -> None:
    """Refuse an HMAC key-ring entry too short to be a secret, at config build.

    Imported here, not at module scope: the auth package imports the config.
    """
    ring = getattr(config, "jwt_keys", None)
    if not ring:
        return
    from baselith.core.auth._jwt_keys import parse_key_map, validate_hmac_ring

    validate_hmac_ring(parse_key_map(ring), config.jwt_algorithm)


def check_insecure_defaults(config: SecurityConfig) -> None:
    """Refuse or warn about dangerous security configuration.

    Args:
        config: A fully-built :class:`~baselith.core.config.security.SecurityConfig`.

    Raises:
        ValueError: The configuration is exploitable as written — see the
            module docstring for which cases refuse rather than warn.
    """
    if config.auth_required and not config.secret_key:
        raise ValueError(
            "SECRET_KEY is required when AUTH_REQUIRED=true. "
            'Generate one with: python -c "import secrets; print(secrets.token_urlsafe(64))"'
        )
    if config.secret_key and len(config.secret_key.get_secret_value()) < 32:
        raise ValueError("SECRET_KEY is too short. Minimum length is 32 characters.")
    check_template_placeholders(config)
    check_admin_password_posture(config)
    _check_jwt_ring(config)
    if config.admin_pass and config.admin_pass.get_secret_value() in (
        "password",
        "changeme",
        "admin",
    ):
        raise ValueError(
            "SECURITY: ADMIN_PASS is set to an insecure default ('password', 'changeme', or 'admin'). "
            "Change it before deploying to production."
        )
    # The API-key path hashes with SHA-256 rather than a password KDF
    # (baselith/core/auth/api_keys.py), which is only sound while the keys are
    # high-entropy random tokens. Nothing enforced that premise, so a
    # hand-typed short key silently got password-grade treatment from a
    # fast hash. Warn rather than raise: existing deployments (and tests)
    # carry short keys, and locking them out at import time is worse than
    # telling the operator to rotate. Only the minimum length is logged —
    # never a count or any value derived from the keys themselves.
    has_short_key = any(
        len(key.get_secret_value()) < MIN_API_ENTROPY_CHARS
        for key in (
            *config.api_keys_user,
            *config.api_keys_admin,
            *config.api_keys_job,
            *config.api_keys_scoped,
        )
    )
    if has_short_key:
        logger.warning(
            "SECURITY: at least one configured API key is shorter than %d "
            "characters. API keys are hashed with SHA-256 (fast, correct for "
            "random tokens) — a short or guessable key is brute-forceable. "
            'Mint keys with: python -c "import secrets; '
            'print(secrets.token_urlsafe(32))"',
            MIN_API_ENTROPY_CHARS,
        )

    if "*" in config.allow_origins:
        if config.admin_pass or config.admin_pass_hashed:
            # Wildcard + admin credentials (plain or hashed) is a critical
            # vulnerability: the CSRF Origin check becomes a no-op under
            # wildcard, while browsers replay cached Basic-auth credentials
            # on cross-site form POSTs against the admin router/console.
            raise ValueError(
                "SECURITY CRITICAL: 'ALLOW_ORIGINS' contains '*' (wildcard) while "
                "'ADMIN_PASS' or 'ADMIN_PASS_HASHED' is set. "
                "Cross-origin credentialed requests (CORS) are disabled for wildcards, which will "
                "break the Admin Console. You MUST explicitly list allowed origins or use a specific domain "
                "for production."
            )
        logger.warning(
            "SECURITY: 'ALLOW_ORIGINS' contains '*' (wildcard). "
            "Cross-origin requests will be allowed from ANY site, but credentials (cookies/auth) "
            "will be disabled by the framework for security."
        )


__all__ = [
    "MIN_API_ENTROPY_CHARS",
    "MIN_PLAINTEXT_ADMIN_PASS_CHARS",
    "check_admin_password_posture",
    "check_insecure_defaults",
    "is_template_placeholder",
]
