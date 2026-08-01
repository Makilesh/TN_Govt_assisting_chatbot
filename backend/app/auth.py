"""Authentication and identity.

The pilot trusted the client for both identities, which is the single most
serious defect in a government records system:

  * the citizen's phone number arrived in the request body, so anyone could file
    a grievance in anyone else's name;
  * the officer's role arrived in an `X-Role` header, so `curl -H "X-Role: cm_cell"`
    read every sealed corruption complaint in the state.

Both are now server-asserted. A citizen proves a phone number via OTP once and
receives a short-lived HMAC-signed token; a grievance is filed against the
identity inside that token and never against a body field. An officer logs in
with a password and receives a token carrying the role, district and ward read
from their DB record — the client cannot state its own authority.

Tokens, hashing and passwords are stdlib (hmac / hashlib / secrets). The one
exception is the encrypted contact detail carried in a citizen token, which
delegates to `crypto.py` — see that module for why a reversible copy of the
phone number has to exist at all.

Nothing here needs to be swapped when the state fronts this with its own SSO —
replace `issue_officer_token` with the identity provider's assertion and the
rest holds.
"""
from __future__ import annotations
import base64, hashlib, hmac, json, secrets, time
from typing import Any

from fastapi import Header, HTTPException

from . import config, crypto

_PBKDF2_ROUNDS = 200_000


# ---------------------------------------------------------------------------
# Signed tokens
# ---------------------------------------------------------------------------
def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(txt: str) -> bytes:
    return base64.urlsafe_b64decode(txt + "=" * (-len(txt) % 4))


def _sign(payload: bytes) -> str:
    return _b64e(hmac.new(config.SECRET_KEY.encode(), payload, hashlib.sha256).digest())


def issue_token(claims: dict[str, Any], ttl_minutes: int) -> str:
    body = {**claims, "exp": int(time.time()) + ttl_minutes * 60}
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
    return f"{_b64e(raw)}.{_sign(raw)}"


def read_token(token: str | None) -> dict[str, Any] | None:
    """Return the claims of a valid, unexpired token, else None."""
    if not token or "." not in token:
        return None
    encoded, sig = token.rsplit(".", 1)
    try:
        raw = _b64d(encoded)
    except Exception:  # noqa: BLE001 — malformed base64 is just an invalid token
        return None
    if not hmac.compare_digest(_sign(raw), sig):
        return None
    try:
        claims = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(claims, dict) or claims.get("exp", 0) < time.time():
        return None
    return claims


def _bearer(header: str | None) -> str | None:
    if not header:
        return None
    parts = header.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return header.strip()


# ---------------------------------------------------------------------------
# Personal data at rest (DPDP Act 2023, s.8 — reasonable security safeguards)
# ---------------------------------------------------------------------------
def normalize_phone(phone: str) -> str:
    """Reduce any input form (+91 98…, 0 98…, 98…) to the 10-digit subscriber number."""
    digits = "".join(c for c in (phone or "") if c.isdigit())
    if len(digits) > 10:
        digits = digits[-10:]
    return digits


def hash_phone(phone: str) -> str:
    """Keyed hash of the reporter's number.

    Keyed rather than plain SHA-256 on purpose: a 10-digit number has only 10^10
    possibilities, so an unkeyed digest of a leaked database is reversible by
    brute force in minutes. The key never leaves the environment.
    """
    return hmac.new(config.SECRET_KEY.encode(), normalize_phone(phone).encode(),
                    hashlib.sha256).hexdigest()


def phone_last4(phone: str) -> str:
    return normalize_phone(phone)[-4:]


def hash_code(code: str, salt: str) -> str:
    """Digest for an OTP at rest, so a database read cannot replay a live code."""
    return hmac.new(config.SECRET_KEY.encode(), f"{salt}:{code}".encode(),
                    hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# Officer passwords
# ---------------------------------------------------------------------------
def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), _PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${_PBKDF2_ROUNDS}${salt}${dk.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        algo, rounds, salt, digest = stored.split("$", 3)
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(rounds))
    return hmac.compare_digest(dk.hex(), digest)


# ---------------------------------------------------------------------------
# Identities
# ---------------------------------------------------------------------------
class Citizen:
    __slots__ = ("phone_hash", "last4", "contact_enc")

    def __init__(self, phone_hash: str, last4: str, contact_enc: str | None = None):
        self.phone_hash = phone_hash
        self.last4 = last4
        # Encrypted destination for SMS, carried from OTP verification — the
        # only moment the platform legitimately holds the plaintext number.
        # Copied onto the grievance so the delivery job can reach the citizen.
        self.contact_enc = contact_enc


class OfficerIdentity:
    __slots__ = ("id", "name", "role", "department", "district", "ward")

    def __init__(self, id: str, name: str, role: str, department: str | None,
                 district: str | None, ward: str | None):
        self.id, self.name, self.role = id, name, role
        self.department, self.district, self.ward = department, district, ward

    @property
    def can_write(self) -> bool:
        return self.role not in config.READ_ONLY_ROLES

    @property
    def sees_sensitive(self) -> bool:
        return self.role in config.SENSITIVE_CLEARED_ROLES

    @property
    def statewide(self) -> bool:
        """Only the CM Cell and audit see every district at once."""
        return self.role in ("cm_cell", "auditor")


def issue_citizen_token(phone: str) -> str:
    return issue_token(
        {"typ": "citizen", "sub": hash_phone(phone), "l4": phone_last4(phone),
         "c": crypto.encrypt(normalize_phone(phone))},
        config.CITIZEN_TOKEN_TTL_MIN,
    )


def issue_officer_token(officer) -> str:
    return issue_token(
        {"typ": "officer", "sub": officer.id, "name": officer.name, "role": officer.role,
         "dept": officer.department, "dist": officer.district, "ward": officer.ward},
        config.OFFICER_TOKEN_TTL_MIN,
    )


def current_citizen(authorization: str | None = Header(default=None)) -> Citizen:
    claims = read_token(_bearer(authorization))
    if not claims or claims.get("typ") != "citizen":
        raise HTTPException(401, "Phone not verified — request an OTP first")
    return Citizen(claims["sub"], claims.get("l4", ""), claims.get("c"))


def optional_citizen(authorization: str | None = Header(default=None)) -> Citizen | None:
    claims = read_token(_bearer(authorization))
    if not claims or claims.get("typ") != "citizen":
        return None
    return Citizen(claims["sub"], claims.get("l4", ""), claims.get("c"))


def current_officer(authorization: str | None = Header(default=None)) -> OfficerIdentity:
    claims = read_token(_bearer(authorization))
    if not claims or claims.get("typ") != "officer":
        raise HTTPException(401, "Officer sign-in required")
    return OfficerIdentity(claims["sub"], claims.get("name", claims["sub"]), claims["role"],
                           claims.get("dept"), claims.get("dist"), claims.get("ward"))


def require_write(officer: OfficerIdentity) -> None:
    if not officer.can_write:
        raise HTTPException(403, f"{officer.role} is read-only")
