"""
Token-lifecycle configuration: refresh-token lifetime, HMAC ring posture, JWKS age.

Four knobs that bound how long a credential - or the key that verifies it -
stays trusted after the situation that justified trusting it changed:

* a refresh-token *family* may not be rotated forever;
* the deployment ``SECRET_KEY`` stops being a permanent verification key once a
  key ring is configured, so rotating through the ring really retires it;
* an identity provider's signing keys are re-read on a schedule, so a key the
  provider withdrew stops verifying without a restart;
* a verdict that "this credential is not revoked" is remembered in process for
  at most a few seconds, so a revocation made on another worker is honoured
  after at most that long.

Kept apart from :mod:`baselith.core.config.security` (which sits at the file-size
cap) rather than squeezed into it.
"""

from pydantic import Field
from pydantic_settings import SettingsConfigDict

from baselith.core.config._aliased import AliasedSettings
from baselith.core.config.overrides import overridable

#: Seconds in a day, for the day-denominated refresh setting.
SECONDS_PER_DAY = 86_400


class TokenLifecycleConfig(AliasedSettings):
    """Lifetime and rotation posture of tokens and their verification keys."""

    model_config = SettingsConfigDict(case_sensitive=False, extra="ignore")

    # Longest a refresh-token family may keep being rotated, counted from the
    # login that started it. Every rotation otherwise grants a fresh
    # ``JWT_REFRESH_LIFETIME``-long token, so a stolen refresh token that is
    # used before it expires never dies. 0 disables the cap (the behaviour
    # before this setting existed).
    jwt_refresh_absolute_lifetime_days: int = Field(
        default=30,
        alias="JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS",
        ge=0,
        description=(
            "Absolute lifetime of a refresh-token family in days, counted from "
            "the login that started it; rotation past it is refused and the "
            "user signs in again. 0 disables the cap."
        ),
    )

    # With a ``JWT_KEYS`` ring configured, a token carrying no ``kid`` is still
    # verified against SECRET_KEY. True (default) keeps that so tokens minted
    # before the ring existed stay valid; false refuses every kid-less token
    # once a ring is configured, which is what retires a leaked SECRET_KEY.
    jwt_accept_legacy_secret_key: bool = Field(
        default=True,
        alias="JWT_ACCEPT_LEGACY_SECRET_KEY",
        description=(
            "With a JWT_KEYS ring configured, keep verifying kid-less tokens "
            "against SECRET_KEY (default). Set false once the tokens minted "
            "before the ring have expired, so a leaked SECRET_KEY is retired by "
            "rotating through the ring. No effect without a ring."
        ),
    )

    # Longest the verifier trusts a fetched JWKS before reading it again. A
    # provider that withdraws a key (compromise, offboarding) is honoured after
    # at most this long, instead of at the next restart.
    oidc_jwks_max_age_seconds: int = Field(
        default=3600,
        alias="OIDC_JWKS_MAX_AGE_SECONDS",
        ge=60,
        description=(
            "Maximum age in seconds of the cached OIDC JWKS before it is "
            "re-fetched (single flight). If the provider cannot be reached the "
            "last known set keeps serving and the fetch is retried shortly."
        ),
    )

    # How long one worker remembers that a credential was NOT revoked: the API-key
    # denylist, and the verified local-JWT and OIDC token. A revocation made on
    # the same worker evicts the entry at once; one made on another worker (or
    # directly in Redis) reaches this one after at most this long. A read that
    # fails is never remembered, and nothing outlives the token's own ``exp``.
    auth_revocation_cache_seconds: float = Field(
        default=5.0,
        alias="AUTH_REVOCATION_CACHE_SECONDS",
        ge=0,
        le=5,
        description=(
            "Seconds a worker remembers that an API key / JWT / OIDC token was "
            "not revoked before it asks Redis again: the staleness bound of a "
            "cross-worker revocation (0 disables the cache; maximum 5)."
        ),
    )

    @property
    def refresh_absolute_lifetime_seconds(self) -> int:
        """The absolute refresh-family lifetime in seconds (0 = disabled)."""
        return self.jwt_refresh_absolute_lifetime_days * SECONDS_PER_DAY


_token_lifecycle_config: TokenLifecycleConfig | None = None


@overridable(TokenLifecycleConfig)
def get_token_lifecycle_config() -> TokenLifecycleConfig:
    """Get or create the global token-lifecycle configuration instance."""
    global _token_lifecycle_config
    if _token_lifecycle_config is None:
        _token_lifecycle_config = TokenLifecycleConfig()
    return _token_lifecycle_config


__all__ = [
    "SECONDS_PER_DAY",
    "TokenLifecycleConfig",
    "get_token_lifecycle_config",
]
