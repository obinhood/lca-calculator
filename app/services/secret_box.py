"""Encrypting a secret the platform must be able to READ BACK, with a key it does not store.

Every credential this codebase held until now was one it ISSUED: the tenant key, API
tokens, PACT client secrets. Those are stored as a SHA-256 hash, because the platform only
ever has to check them. A credential a PARTNER issued to us is the opposite case — to
authenticate to the partner we must present it, so a hash is useless and the plaintext must
be recoverable. That is what this module is for, and the only thing it is for.

FAIL CLOSED, IN BOTH DIRECTIONS
-------------------------------
The key comes from the environment (`PACT_OUTBOUND_SECRET_KEY`) and never from the
database it protects — a key stored beside its ciphertext is a second copy of the
plaintext. When the key is absent or malformed:

  * `encrypt` RAISES. A secret is never stored unencrypted "for now", and never stored
    under a placeholder key that somebody means to replace.
  * `decrypt` RAISES. The caller (the delivery worker) records the event as undeliverable
    for configuration. It does not drop the event, and it does not send it without the
    credential the recipient requires.

Fernet (AES-128-CBC + HMAC-SHA256, from `cryptography`) rather than anything assembled
here from `hashlib`: the standard library has no authenticated cipher, and a home-made one
is the defect, not the fix. Several comma-separated keys may be configured; the FIRST
encrypts and every one decrypts, so a key can be rotated without a flag day.

No message raised from here contains the key, the plaintext or the ciphertext.
"""
import os
from typing import Optional

KEY_ENV_VAR = "PACT_OUTBOUND_SECRET_KEY"


class SecretKeyUnavailable(Exception):
    """The encryption key is not configured, or is not a usable key."""


class SecretUndecryptable(Exception):
    """A stored ciphertext does not open under any configured key."""


def _cipher(environ: Optional[dict] = None):
    from cryptography.fernet import Fernet, MultiFernet
    env = os.environ if environ is None else environ
    raw = (env.get(KEY_ENV_VAR) or "").strip()
    if not raw:
        raise SecretKeyUnavailable(
            f"{KEY_ENV_VAR} is not set, so a partner-issued secret can be neither stored "
            f"nor read. Set it to a Fernet key (Fernet.generate_key()).")
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    try:
        fernets = [Fernet(k.encode("ascii")) for k in keys]
    except (ValueError, TypeError, UnicodeEncodeError):
        # Deliberately not chained to the original exception, whose message could
        # quote the malformed value.
        raise SecretKeyUnavailable(
            f"{KEY_ENV_VAR} is set but is not a valid Fernet key (32 url-safe "
            f"base64-encoded bytes; several may be given, comma-separated)") from None
    return MultiFernet(fernets)


def key_configured(environ: Optional[dict] = None) -> bool:
    """True only if a usable key is configured. Never raises."""
    try:
        _cipher(environ)
    except SecretKeyUnavailable:
        return False
    return True


def encrypt(plaintext: str, environ: Optional[dict] = None) -> str:
    """Ciphertext for `plaintext`, or SecretKeyUnavailable. Never a plaintext fallback."""
    if not isinstance(plaintext, str) or not plaintext:
        raise ValueError("refusing to encrypt an empty secret")
    return _cipher(environ).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt(ciphertext: str, environ: Optional[dict] = None) -> str:
    """The plaintext, or SecretKeyUnavailable / SecretUndecryptable."""
    from cryptography.fernet import InvalidToken
    cipher = _cipher(environ)
    try:
        return cipher.decrypt((ciphertext or "").encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, ValueError, TypeError):
        raise SecretUndecryptable(
            "the stored secret does not decrypt under any configured key — the key was "
            "rotated without keeping the old one, or the row was altered") from None
