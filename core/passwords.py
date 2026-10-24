"""Argon2 password hashing with transparent upgrade of legacy PBKDF2 hashes."""
import hashlib
import hmac
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, encoded: str) -> tuple[bool, str | None]:
    if encoded.startswith("pbkdf2_sha256$"):
        try:
            _, salt_hex, digest_hex = encoded.split("$", 2)
            actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 310_000)
            valid = hmac.compare_digest(actual.hex(), digest_hex)
        except (ValueError, TypeError):
            valid = False
        return valid, hash_password(password) if valid else None
    try:
        valid = _hasher.verify(encoded, password)
        return valid, hash_password(password) if _hasher.check_needs_rehash(encoded) else None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False, None


def new_session_secret() -> str:
    return secrets.token_urlsafe(48)
