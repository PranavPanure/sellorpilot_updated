"""Provisioning helpers for tenant credentials and encrypted merchant settings."""
import hashlib
import json
import secrets
from contextvars import ContextVar
from contextlib import contextmanager
from typing import Any
from core.config import settings

current_tenant_settings: ContextVar[dict[str, Any]] = ContextVar("sellerpilot_tenant_settings", default={})


def tenant_setting(name: str) -> Any:
    """Return encrypted tenant config, allowing legacy env fallback only in development."""
    values = current_tenant_settings.get()
    if name in values:
        return values[name]
    if settings.APP_ENV == "production" and name not in {"META_APP_SECRET", "META_WEBHOOK_VERIFY_TOKEN"}:
        return "" if isinstance(getattr(settings, name, ""), str) else None
    return getattr(settings, name, "")


def hash_api_key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def new_api_key() -> str:
    return "sp_live_" + secrets.token_urlsafe(36)


def encrypt_tenant_settings(values: dict[str, Any]) -> str:
    if not settings.TENANT_ENCRYPTION_KEY:
        raise RuntimeError("TENANT_ENCRYPTION_KEY must be configured to save merchant credentials.")
    from cryptography.fernet import Fernet
    return Fernet(settings.TENANT_ENCRYPTION_KEY.encode("ascii")).encrypt(
        json.dumps(values, separators=(",", ":")).encode("utf-8")).decode("ascii")


def decrypt_tenant_settings(value: str) -> dict[str, Any]:
    if not value:
        return {}
    if not settings.TENANT_ENCRYPTION_KEY:
        raise RuntimeError("TENANT_ENCRYPTION_KEY is required to read merchant credentials.")
    from cryptography.fernet import Fernet
    return json.loads(Fernet(settings.TENANT_ENCRYPTION_KEY.encode("ascii")).decrypt(value.encode("ascii")))


@contextmanager
def activate_tenant(db, tenant_id: str):
    """Set tenant scope and decrypt that tenant's credentials for background work."""
    from db.tenant_scope import current_tenant_id
    token = current_tenant_id.set(tenant_id)
    values_token = current_tenant_settings.set({})
    try:
        from db.tenant_models import TenantORM
        tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
        if tenant and tenant.encrypted_settings:
            values_token = current_tenant_settings.set(decrypt_tenant_settings(tenant.encrypted_settings))
        yield
    finally:
        current_tenant_settings.reset(values_token)
        current_tenant_id.reset(token)
