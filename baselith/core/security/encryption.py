"""Application-level encryption-at-rest primitives.

Provides authenticated, versioned field encryption built on AES-256-GCM. The
encryptor is intentionally domain-agnostic: it turns a ``str`` into an opaque,
self-describing token and back, so callers (storage layers, PII columns,
cached payloads) can protect data at rest without coupling to a specific
database or ORM.

Design goals
------------
- **Authenticated encryption.** AES-GCM provides confidentiality *and*
  integrity (tampered ciphertext fails to decrypt).
- **Key versioning + rotation.** Each token embeds the id of the key that
  produced it. Multiple keys can be loaded at once: encryption always uses the
  *active* key while decryption transparently selects the embedded key id. To
  rotate, add a new key, mark it active, and move the data across with
  :meth:`FieldEncryptor.rewrap` — old ciphertext keeps decrypting until fully
  migrated.
- **Key derivation.** Operators may supply either raw 32-byte keys (base64) or
  arbitrary passphrases; passphrases are stretched to 32 bytes with HKDF-SHA256
  (:mod:`baselith.core.security.key_material`). A short passphrase still works
  but is reported as weak when the configuration is built.
- **Context binding.** A caller can bind a ciphertext to where it lives (tenant,
  table, column, row id). The binding is authenticated, so a token copied into
  another row, column or tenant fails to decrypt instead of being served.

Token format (URL-safe base64, ``:`` separated)::

    enc:v1:<key_id>:<b64(nonce(12) || ciphertext || tag)>    # unbound
    enc:v2:<key_id>:<b64(nonce(12) || ciphertext || tag)>    # bound to a context

``v1`` is the format every earlier release wrote and still decrypts. ``v2``
differs only in the version label: it tells :meth:`FieldEncryptor.decrypt`
that the AES-GCM associated data is a caller-supplied context, which must then
be supplied again. Nothing is bound unless the caller asks, so a deployment
that never passes ``context`` keeps writing ``v1``.

The ``enc:`` prefix lets :meth:`FieldEncryptor.is_encrypted` cheaply detect
tokens. :meth:`FieldEncryptor.encrypt` does **not** treat it as a reason to
skip work: a user value that merely begins with ``enc:`` is data, and storing it
in clear (as the previous idempotence shortcut did) both leaked it and made it
unreadable later. Code that must tolerate a column mixing tokens and plaintext
uses :meth:`FieldEncryptor.encrypt_if_plain`.
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr

from baselith.core.security.key_material import derive_key as _derive_key
from baselith.core.security.key_material import pad_b64 as _pad_b64

#: Token scheme prefix and version labels. ``v1`` is unbound (or bound to a raw
#: caller-managed AAD); ``v2`` carries a context that must be re-supplied.
_PREFIX = "enc"
_VERSION = "v1"
_BOUND_VERSION = "v2"
_VERSIONS = (_VERSION, _BOUND_VERSION)
#: AES-GCM standard nonce size (96 bits).
_NONCE_BYTES = 12
#: Domain separator prepended to a context before it becomes AES-GCM AAD, so a
#: context can never collide with an AAD a caller passed to ``*_bytes`` directly.
_CONTEXT_DOMAIN = b"baselithcore.field-context.v2\x00"

#: A binding may be given as text or as bytes (see :func:`field_context`).
Context = str | bytes


class EncryptionError(Exception):
    """Base class for encryption/decryption failures."""


class DecryptionError(EncryptionError):
    """Raised when a token cannot be authenticated or decrypted.

    Covers tampered ciphertext, an unknown key id, and malformed tokens. The
    message never includes plaintext or key material.
    """


def field_context(*parts: str | int) -> bytes:
    """Encode where a value lives into an unambiguous binding.

    Each part is length-prefixed, so ``("a:b", "c")`` and ``("a", "b:c")``
    cannot produce the same context — which a plain ``":".join`` would allow.

    Args:
        *parts: Whatever pins the value in place, outermost first, e.g.
            ``tenant_id, "users", "ssn", row_id``.

    Returns:
        Bytes to pass as ``context=`` to :meth:`FieldEncryptor.encrypt` and
        :meth:`FieldEncryptor.decrypt`.

    Raises:
        EncryptionError: If no part is given.
    """
    if not parts:
        raise EncryptionError("A context needs at least one part.")
    out = bytearray()
    for part in parts:
        encoded = str(part).encode("utf-8")
        out += len(encoded).to_bytes(4, "big") + encoded
    return bytes(out)


def _context_aad(context: Context) -> bytes:
    """AES-GCM associated data for ``context`` (domain-separated)."""
    raw = context.encode("utf-8") if isinstance(context, str) else bytes(context)
    if not raw:
        raise EncryptionError("A context must not be empty.")
    return _CONTEXT_DOMAIN + raw


def _resolve_binding(
    aad: bytes | None, context: Context | None
) -> tuple[bytes | None, bool]:
    """The AAD to use and whether it is a context (``v2``) binding."""
    if aad is not None and context is not None:
        raise EncryptionError("Pass either aad or context, not both.")
    if context is not None:
        return _context_aad(context), True
    return aad, False


@dataclass(frozen=True)
class _Key:
    """An immutable, in-memory AES key bound to its id."""

    key_id: str
    aesgcm: AESGCM


class FieldEncryptor:
    """Versioned AES-256-GCM encryptor for at-rest field protection.

    Construct via :meth:`from_keys` (operator-facing secret strings) rather than
    directly. The encryptor is stateless beyond its loaded keys and therefore
    safe to share across threads and async tasks.
    """

    def __init__(self, keys: dict[str, _Key], active_key_id: str) -> None:
        if not keys:
            raise EncryptionError("FieldEncryptor requires at least one key.")
        if active_key_id not in keys:
            raise EncryptionError(
                f"Active key id {active_key_id!r} is not among loaded keys."
            )
        self._keys = keys
        self._active_key_id = active_key_id

    @classmethod
    def from_keys(
        cls,
        keys: dict[str, SecretStr | str],
        active_key_id: str | None = None,
    ) -> FieldEncryptor:
        """Build an encryptor from a mapping of ``key_id -> secret``.

        Args:
            keys: Mapping of opaque key ids to secret material (raw base64 key
                or passphrase). Key ids must not contain ``:``.
            active_key_id: Id of the key used for *new* encryptions. Defaults to
                the single provided key, or fails if ambiguous.

        Returns:
            A configured :class:`FieldEncryptor`.

        Raises:
            EncryptionError: If no keys are supplied, an id contains ``:``, or
                ``active_key_id`` is omitted with multiple keys.
        """
        if not keys:
            raise EncryptionError("At least one encryption key must be provided.")
        built: dict[str, _Key] = {}
        for key_id, secret in keys.items():
            if ":" in key_id:
                raise EncryptionError(f"Key id {key_id!r} must not contain ':'.")
            raw = secret.get_secret_value() if isinstance(secret, SecretStr) else secret
            built[key_id] = _Key(key_id=key_id, aesgcm=AESGCM(_derive_key(raw)))
        if active_key_id is None:
            if len(built) != 1:
                raise EncryptionError(
                    "active_key_id is required when multiple keys are loaded."
                )
            active_key_id = next(iter(built))
        return cls(built, active_key_id)

    @property
    def active_key_id(self) -> str:
        """Id of the key used for new encryptions."""
        return self._active_key_id

    @staticmethod
    def is_encrypted(value: str) -> bool:
        """Return ``True`` if ``value`` looks like an encryption token.

        Used to keep decryption tolerant (pass through plaintext during
        migration). Matches any version of the scheme, so a token from an
        unsupported version is still recognised as a token and surfaces as a
        :class:`DecryptionError` rather than being silently treated as
        plaintext. It is a *prefix* test, not proof of authenticity: never use
        it to decide that a value needs no encryption.
        """
        return isinstance(value, str) and value.startswith(f"{_PREFIX}:")

    @staticmethod
    def is_context_bound(token: str) -> bool:
        """Return ``True`` if ``token`` was written with a ``context`` binding.

        Lets a migration tell the rows it has already bound from the legacy
        ones it still has to :meth:`rewrap`.
        """
        return isinstance(token, str) and token.startswith(
            f"{_PREFIX}:{_BOUND_VERSION}:"
        )

    def encrypt(self, plaintext: str, *, context: Context | None = None) -> str:
        """Encrypt a string, returning a self-describing token.

        Always encrypts: an input that happens to start with ``enc:`` is
        ordinary data and is protected like any other. (Earlier releases
        returned such inputs unchanged, which stored a user's value in clear.)

        Args:
            plaintext: The value to protect.
            context: Optional binding for the value's location — tenant, table,
                column, row id (see :func:`field_context`). The ciphertext then
                decrypts only when the same context is supplied, so copying it
                into another row fails instead of being served.

        Returns:
            An ``enc:v1:<key_id>:<b64>`` token, or ``enc:v2:...`` when bound.
        """
        return self.encrypt_bytes(plaintext.encode("utf-8"), context=context)

    def encrypt_if_plain(self, value: str, *, context: Context | None = None) -> str:
        """Encrypt ``value`` unless it is already *our* ciphertext.

        For migrating a column that mixes tokens and legacy plaintext. The test
        is authentication, not the ``enc:`` prefix: a value only counts as
        already encrypted when it decrypts under a loaded key (and ``context``),
        so a user value that merely looks like a token is encrypted anyway.
        Never use it to avoid thinking about whether a field is encrypted.

        Args:
            value: A stored value, token or plaintext.
            context: The binding the token must carry to count as ours.

        Returns:
            ``value`` unchanged if it authenticates, else its encryption.
        """
        if self.is_encrypted(value):
            try:
                self.decrypt_bytes(value, context=context)
            except DecryptionError:
                pass  # not ours: ordinary data that looks like a token
            else:
                return value
        return self.encrypt(value, context=context)

    def encrypt_bytes(
        self,
        data: bytes,
        *,
        aad: bytes | None = None,
        context: Context | None = None,
    ) -> str:
        """Encrypt raw bytes with optional associated data (AAD) or a context.

        Args:
            data: Plaintext bytes.
            aad: Optional additional authenticated data bound to the ciphertext
                (e.g. a tenant id or column name). The same AAD must be supplied
                to :meth:`decrypt_bytes`. Writes ``v1``; the token does not say
                it is bound, so the reader has to know.
            context: A self-describing binding instead of ``aad`` (writes
                ``v2``). Mutually exclusive with ``aad``.

        Returns:
            An ``enc:v1:<key_id>:<b64>`` token, or ``enc:v2:...`` for a context.

        Raises:
            EncryptionError: If both ``aad`` and ``context`` are given, or the
                context is empty.
        """
        bound_aad, bound = _resolve_binding(aad, context)
        key = self._keys[self._active_key_id]
        nonce = os.urandom(_NONCE_BYTES)
        ciphertext = key.aesgcm.encrypt(nonce, data, bound_aad)
        blob = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")
        version = _BOUND_VERSION if bound else _VERSION
        return f"{_PREFIX}:{version}:{key.key_id}:{blob}"

    def decrypt(
        self,
        token: str,
        *,
        aad: bytes | None = None,
        context: Context | None = None,
        require_context: bool = False,
    ) -> str:
        """Decrypt a token back to its original string.

        Values that are not tokens are returned unchanged, easing rollout over
        existing plaintext data.

        Args:
            token: An ``enc:v1`` / ``enc:v2`` token, or a plaintext passthrough.
            aad: Associated data supplied at encryption time via ``aad``.
            context: The binding supplied at encryption time. Required for a
                ``v2`` token. A ``v1`` token carries no binding, so it still
                decrypts when a context is passed (rows written before the
                caller started binding) unless ``require_context`` is set.
            require_context: Refuse a token that is not context-bound. Turn it
                on once every row has been re-bound, so a legacy unbound token
                copied in from elsewhere can no longer be served.

        Returns:
            The decrypted UTF-8 string (or the input if not a token).

        Raises:
            DecryptionError: On tampering, unknown key id, a missing or wrong
                context, or a malformed token.
        """
        if not self.is_encrypted(token):
            return token
        data = self.decrypt_bytes(
            token, aad=aad, context=context, require_context=require_context
        )
        return data.decode("utf-8")

    def decrypt_bytes(
        self,
        token: str,
        *,
        aad: bytes | None = None,
        context: Context | None = None,
        require_context: bool = False,
    ) -> bytes:
        """Decrypt a token to raw bytes (see :meth:`decrypt` for the arguments).

        Raises:
            DecryptionError: On tampering, unknown key id, a missing or wrong
                context, or a malformed token.
        """
        try:
            prefix, version, key_id, blob = token.split(":", 3)
        except ValueError as exc:
            raise DecryptionError("Malformed encryption token.") from exc
        if prefix != _PREFIX or version not in _VERSIONS:
            raise DecryptionError(f"Unsupported token scheme {prefix}:{version}.")
        bound = version == _BOUND_VERSION
        open_aad = self._open_aad(bound, aad, context, require_context)
        key = self._keys.get(key_id)
        if key is None:
            raise DecryptionError(f"Unknown encryption key id {key_id!r}.")
        try:
            raw = base64.urlsafe_b64decode(_pad_b64(blob))
        except ValueError as exc:  # binascii.Error is a ValueError
            raise DecryptionError("Token payload is not valid base64.") from exc
        if len(raw) <= _NONCE_BYTES:
            raise DecryptionError("Token payload is truncated.")
        nonce, ciphertext = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
        try:
            plaintext: bytes = key.aesgcm.decrypt(nonce, ciphertext, open_aad)
            return plaintext
        except InvalidTag as exc:
            raise DecryptionError(
                "Authentication failed: ciphertext was tampered with or the "
                "wrong key/AAD/context was used."
            ) from exc

    @staticmethod
    def _open_aad(
        bound: bool,
        aad: bytes | None,
        context: Context | None,
        require_context: bool,
    ) -> bytes | None:
        """The AAD to authenticate a token with, enforcing its binding rules."""
        if aad is not None and context is not None:
            raise EncryptionError("Pass either aad or context, not both.")
        if bound:
            if context is None:
                raise DecryptionError(
                    "Token is bound to a context; supply the context it was "
                    "encrypted with."
                )
            return _context_aad(context)
        if require_context:
            raise DecryptionError("Token is not bound to a context.")
        # An unbound ``v1`` token ignores a context: it was written before the
        # caller bound anything, and its AAD (if any) is the raw ``aad``.
        return aad

    def rewrap(
        self,
        token: str,
        *,
        aad: bytes | None = None,
        context: Context | None = None,
        to_context: Context | None = None,
    ) -> str:
        """Re-encrypt ``token`` under the active key — the rotation primitive.

        Decrypts with whichever key id the token names and encrypts the result
        with the active key, so moving off a retired or weak key is one call per
        row: add the new key, make it active, ``rewrap`` every row that
        :meth:`needs_rotation`, then drop the old key.

        The binding is carried over: a ``context`` (or raw ``aad``) given for
        reading is re-applied for writing. Pass ``to_context`` to bind a legacy
        unbound row, or to move a row to a different context. A value that is
        not a token is encrypted (plaintext rows migrate the same way).

        Args:
            token: A stored token, or legacy plaintext.
            aad: Raw AAD the token was written with, if any.
            context: Context the token was written with, if any.
            to_context: Bind the result to this context instead.

        Returns:
            A fresh token under the active key.

        Raises:
            DecryptionError: If ``token`` does not authenticate. Nothing is
                written on failure, so a bad row is reported, not damaged.
        """
        data = (
            self.decrypt_bytes(token, aad=aad, context=context)
            if self.is_encrypted(token)
            else token.encode("utf-8")
        )
        if to_context is not None:
            return self.encrypt_bytes(data, context=to_context)
        return self.encrypt_bytes(data, aad=aad, context=context)

    def needs_rotation(self, token: str) -> bool:
        """Return ``True`` if ``token`` was produced by a non-active key.

        Lets a background job find ciphertext eligible for :meth:`rewrap`
        under the current active key.
        """
        if not self.is_encrypted(token):
            return False
        try:
            _, _, key_id, _ = token.split(":", 3)
        except ValueError:
            return False
        return key_id != self._active_key_id


__all__ = [
    "Context",
    "DecryptionError",
    "EncryptionError",
    "FieldEncryptor",
    "field_context",
]
