"""Encrypted-at-rest text for customer identifiers and contact/address values."""
import hashlib
import hmac
from sqlalchemy import Text
from sqlalchemy.types import TypeDecorator
from core.config import settings


def customer_lookup_hash(value: str, tenant_id: str) -> str:
    key = hashlib.sha256(settings.PII_ENCRYPTION_KEY.encode()).digest() if settings.PII_ENCRYPTION_KEY else b"sellerpilot-dev-only-index-key"
    return hmac.new(key, f"{tenant_id}:{value}".encode(), hashlib.sha256).hexdigest()


class EncryptedPII(TypeDecorator):
    """Fernet encrypted text. Plaintext is accepted only for local/test mode."""
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None or not settings.PII_ENCRYPTION_KEY:
            return value
        from cryptography.fernet import Fernet
        return Fernet(settings.PII_ENCRYPTION_KEY.encode("ascii")).encrypt(str(value).encode()).decode("ascii")

    def process_result_value(self, value, dialect):
        if value is None or not settings.PII_ENCRYPTION_KEY or not str(value).startswith("gAAAA"):
            return value
        from cryptography.fernet import Fernet
        return Fernet(settings.PII_ENCRYPTION_KEY.encode("ascii")).decrypt(value.encode("ascii")).decode()
