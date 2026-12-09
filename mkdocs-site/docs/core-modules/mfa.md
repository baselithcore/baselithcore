---
title: Multi-Factor Authentication (TOTP)
description: Time-based one-time-password second factor and recovery codes
---

`baselith/core/auth/mfa.py` adds a **second authentication factor** to BaselithCore:
time-based one-time passwords (TOTP, [RFC 6238](https://www.rfc-editor.org/rfc/rfc6238),
built on HOTP [RFC 4226](https://www.rfc-editor.org/rfc/rfc4226)) plus single-use
recovery codes. It satisfies the multi-factor / continuous-authentication
control of **NIS2 Art. 21(2)(j)**.

The implementation is **standard-library only** — no new dependency — and is
compatible with off-the-shelf authenticator apps (Google Authenticator, Authy,
1Password, Microsoft Authenticator) via the `otpauth://` provisioning URI.

!!! note "Library API — not wired by default"
    No route in the default app performs a TOTP step-up, and nothing reads
    `MFA_ENABLED` beyond the `AuthManager.mfa_enabled` property — setting it
    alone changes nothing. Your login flow calls `AuthManager.mfa`.

## Design

- **Opt-in & additive.** Disabled by default (`MFA_ENABLED=false`). Enabling it
  has no effect on existing JWT / API-key / OIDC paths — it is a step-up your
  application invokes during login, not a middleware that rewrites auth.

- **Storage-agnostic.** The framework does not own a user store, so MFA is a set
  of primitives plus a config-bound `TOTPProvider`. Your application persists
  the enrollment secret (encrypted at rest) and the recovery-code hashes.
- **Secrets stay wrapped.** The shared secret is carried in `pydantic.SecretStr`
  and the plaintext recovery codes are excluded from `repr`, so neither leaks
  via logs or Sentry frames.
- **Constant-time checks.** Both OTP and recovery-code comparisons use
  `hmac.compare_digest` to avoid timing side channels.

## Configuration

| Setting       | Env var       | Default        | Description                                        |
| ------------- | ------------- | -------------- | -------------------------------------------------- |
| `mfa_enabled` | `MFA_ENABLED` | `false`        | Exposed as `AuthManager.mfa_enabled` for your login flow to check; nothing in the framework acts on it. |
| `mfa_issuer`  | `MFA_ISSUER`  | `BaselithCore` | Issuer label shown in the user's authenticator app.|

## Enrollment flow

```python
from baselith.core.auth import get_auth_manager

auth = get_auth_manager()
enrollment = auth.mfa.enroll(account_name="alice@example.com")

# Show the user ONCE — render the URI as a QR code, list the recovery codes:
qr_uri = enrollment.provisioning_uri()      # otpauth://totp/BaselithCore:alice@...
recovery_codes = enrollment.recovery_codes  # plaintext, display-once

# Persist server-side (encrypt the secret with baselith.core.security.encryption):
store.save_mfa(
    user_id="alice",
    secret_ciphertext=encryptor.encrypt(enrollment.secret.get_secret_value()),
    recovery_hashes=list(enrollment.recovery_code_hashes),
)
```

## Verification (login step-up)

```python
secret = decryptor.decrypt(store.load_secret("alice"))

# Primary path: 6-digit TOTP from the authenticator app.
# ALWAYS pass identity= on login step-ups: it engages the replay guard
# (an accepted code cannot be presented twice, RFC 6238 §5.2) and the
# failed-attempt throttle (RFC 4226 §7.3).
if auth.mfa.verify_code(secret, submitted_code, identity="alice"):
    grant_session()

# Fallback: a single-use recovery code.
used = auth.mfa.verify_recovery_code(submitted_code, store.recovery_hashes("alice"))
if used is not None:
    store.consume_recovery_hash("alice", used)   # recovery codes are single-use
    grant_session()
```

`verify_code` tolerates ±1 time step (±30 s) of clock skew by default so a small
client/server drift does not reject a valid code.

### Replay guard & brute-force throttle

With `identity=` supplied, the provider's `TOTPGuard` records the matched
RFC 6238 counter and accepts only strictly newer ones — an observed or phished
code is dead the moment it is first accepted, even though its HMAC still
matches for the rest of the skew window. Failed attempts are throttled per
identity (default: 5 failures → refused for 300 s; success clears the window).

Which guard a provider gets when you do not pass one follows the deployment's
cache backend, the way the A2A nonce ledger and the AP2 replay guard are chosen:

| `CACHE_BACKEND` | Guard | Scope |
| --- | --- | --- |
| `redis` | `RedisTOTPGuard` | Every worker and replica: a code used on one is refused on all |
| anything else | `InMemoryTOTPGuard` | One process |

`RedisTOTPGuard` claims each `(identity, step)` with an atomic `SET NX EX` (so two
workers racing on one code cannot both win), keeps a per-identity high-water mark
so a code older than one already consumed is refused (the strictly-newer rule above,
now fleet-wide), and counts failures in a fixed-window counter that is created with
its TTL so it can never become a permanent lockout. Identities and counters are
hashed into the key. A call Redis cannot answer is answered by the in-memory guard
and a rate-limited warning says so: the per-process protection is the floor, and a
cache outage does not become a login outage. To force a specific guard (or a store
of your own implementing the `TOTPGuard` protocol), pass it:

```python
provider = TOTPProvider(guard=RedisTOTPGuard(sync_redis_client))
```

**Eviction never forgets.** The in-memory guard keeps each table to
`max_identities` (default 10 000) *live* entries and sweeps expired ones first. When
every slot is still inside its window it does **not** evict the oldest to make room,
because a flood of other identities would then reset a victim's lockout or re-open
the code they had just used. Identities already tracked are unaffected; for a *new*
one, `consume` is refused (an acceptance that cannot be remembered is a replay
waiting to happen) and failed attempts share one overflow allowance
(`max_failures` per window across all of them), so throwaway identities cannot buy
unthrottled guessing. A `totp_guard_saturated` warning, once a minute, says the
table is full: at that scale use the Redis guard. A consumed counter is remembered
for `(2 x valid_window + 1) x period + 30` seconds, which the provider computes from
its own settings.

Calls **without** `identity=` remain pure/stateless (back-compat) — reserve
them for non-login checks such as verifying an enrollment confirmation code.

## API surface

| Symbol                                     | Purpose                                                |
| ------------------------------------------ | ------------------------------------------------------ |
| `TOTPProvider`                             | Config-bound facade (obtain via `AuthManager.mfa`).    |
| `MFAEnrollment`                            | Enrollment artifacts (secret, recovery codes/hashes).  |
| `generate_secret()`                        | Mint a base32 shared secret (160-bit default).         |
| `generate_totp(secret, ...)`               | Compute the current TOTP code.                         |
| `verify_totp(secret, code, ...)`           | Verify a code with clock-skew tolerance.               |
| `verify_totp_matched_counter(...)`         | Like `verify_totp`, returns the matched time-step counter (what a replay guard records). |
| `TOTPGuard` / `InMemoryTOTPGuard` / `RedisTOTPGuard` | Replay + brute-force guard protocol, its single-process implementation and the cross-worker one. |
| `provisioning_uri(secret, account_name, issuer, *, period, digits, algorithm)` | Build the `otpauth://` QR-enrollment URI (keyword-only `period`/`digits`/`algorithm` default to `30`/`6`/`"sha1"`). |
| `generate_recovery_codes(count)`           | Mint single-use recovery codes (plaintext, show once). |
| `hash_recovery_code(code)`                 | SHA-256 hash for storage at rest.                      |
| `verify_recovery_code(code, hashes)`       | Constant-time match; returns the consumed hash.        |

All symbols are re-exported from `baselith.core.auth`.

## Operational notes

- **Encrypt the secret at rest.** Use [`baselith/core/security/encryption.py`](security.md)
  (`DATA_ENCRYPTION_KEYS`) — a stored TOTP secret is equivalent to a password.
- **Recovery codes are single-use.** After `verify_recovery_code` returns a hash,
  remove it from the stored set so it cannot be replayed.
- **Enforce MFA on privileged roles first.** Require the step-up for `ADMIN`
  and any identity holding control-plane scopes (`*`, `keys:manage`, …).
