"""Reversible encryption for the one field that has to be readable again.

Hashing the reporter's phone number protects it, but it also makes it
unrecoverable — and a grievance platform that cannot reach the citizen back
cannot keep the promise it makes on the filing slip ("you will receive SMS
updates"). Status changes are made by officers, who never see the number, so
there is no request in which the plaintext is available at send time.

So the number is kept two ways, for two different jobs:
  * `auth.hash_phone` — a keyed, irreversible digest, used for matching and
    ownership checks. This is what queries run against.
  * here — Fernet (AES-128-CBC + HMAC-SHA256, authenticated) so the delivery
    job can recover the number to hand to the SMS gateway, and only for as long
    as the retention policy allows.

The key is derived from SECRET_KEY, so there is exactly one secret to manage.
Rotating SECRET_KEY makes stored ciphertext undecryptable by design: decryption
returns None and the caller degrades to "no contact on file" rather than
crashing a citizen's filing.
"""
from __future__ import annotations
import base64
import hashlib
import logging

from . import config

log = logging.getLogger("nagar_kuraiteer.crypto")

_FERNET = None
_UNAVAILABLE_LOGGED = False


def _fernet():
    """Lazily build the cipher. Returns None if `cryptography` is missing."""
    global _FERNET, _UNAVAILABLE_LOGGED
    if _FERNET is not None:
        return _FERNET
    try:
        from cryptography.fernet import Fernet
    except Exception:  # noqa: BLE001 — an optional dependency, not a crash path
        if not _UNAVAILABLE_LOGGED:
            log.warning("cryptography is not installed — citizen contact details "
                        "will not be stored and SMS notifications cannot be sent")
            _UNAVAILABLE_LOGGED = True
        return None
    # A distinct key from the token-signing use of SECRET_KEY: same secret,
    # separated by domain so a token forgery bug cannot become a decryption key.
    material = hashlib.pbkdf2_hmac("sha256", config.SECRET_KEY.encode(),
                                   b"nagar-kuraiteer/contact-encryption/v1", 100_000)
    _FERNET = Fernet(base64.urlsafe_b64encode(material))
    return _FERNET


def available() -> bool:
    return _fernet() is not None


def encrypt(plaintext: str | None) -> str | None:
    if not plaintext:
        return None
    f = _fernet()
    if f is None:
        return None
    return f.encrypt(plaintext.encode()).decode()


def decrypt(ciphertext: str | None) -> str | None:
    """Plaintext, or None if absent, unreadable, or encrypted under an old key."""
    if not ciphertext:
        return None
    f = _fernet()
    if f is None:
        return None
    try:
        return f.decrypt(ciphertext.encode()).decode()
    except Exception:  # noqa: BLE001 — rotated key or tampered value
        log.warning("stored contact could not be decrypted (key rotated?)")
        return None
