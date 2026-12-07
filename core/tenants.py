"""Provisioning helpers for tenant credentials and encrypted merchant settings."""

import hashlib
import json
import secrets
import threading
import time
from contextvars import ContextVar
from contextlib import contextmanager
from typing import Any
from core.config import settings

current_tenant_settings: ContextVar[dict[str, Any]] = ContextVar(
    "sellerpilot_tenant_settings", default={}
)
_tenant_settings_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_tenant_settings_cache_key: dict[str, tuple[str, str]] = {}
_tenant_settings_cache_lock = threading.RLock()
_TENANT_SETTINGS_CACHE_TTL = 30.0

_PLATFORM_DEFAULT_SETTINGS = {
    "META_GRAPH_API_VERSION",
    "STORE_CURRENCY",
    "STORE_LOCALE",
    "ORDER_EXPIRY_MINUTES",
    "WHATSAPP_TEMPLATE_LANGUAGE",
}


def tenant_setting(name: str) -> Any:
    """Return tenant config with platform defaults for safe settings."""
    values = current_tenant_settings.get()
    if name in values:
        return values[name]
    if settings.APP_ENV == "production" and name not in _PLATFORM_DEFAULT_SETTINGS:
        return "" if isinstance(getattr(settings, name, ""), str) else None
    return getattr(settings, name, "")


def invalidate_tenant_settings_cache(tenant_id: str) -> None:
    with _tenant_settings_cache_lock:
        key = _tenant_settings_cache_key.pop(tenant_id, None)
        if key is not None:
            _tenant_settings_cache.pop(key, None)


def cached_tenant_settings(tenant_id: str) -> dict[str, Any]:
    """Load decrypted tenant settings with a short, write-invalidated cache."""
    now = time.monotonic()
    with _tenant_settings_cache_lock:
        key = _tenant_settings_cache_key.get(tenant_id)
        cached = _tenant_settings_cache.get(key) if key else None
        if cached and cached[0] > now:
            return dict(cached[1])

    from db.base import SessionLocal
    from db.tenant_models import TenantORM

    with SessionLocal() as db:
        tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
        if not tenant or not tenant.encrypted_settings:
            values: dict[str, Any] = {}
            version = str(getattr(tenant, "updated_at", "") or "")
        else:
            updated_at = getattr(tenant, "updated_at", None)
            version = updated_at.isoformat() if updated_at else tenant.encrypted_settings
            with _tenant_settings_cache_lock:
                cached = _tenant_settings_cache.get((tenant_id, version))
                if cached and cached[0] > now:
                    _tenant_settings_cache_key[tenant_id] = (tenant_id, version)
                    return dict(cached[1])
            values = decrypt_tenant_settings(tenant.encrypted_settings)

    key = (tenant_id, version)
    with _tenant_settings_cache_lock:
        previous_key = _tenant_settings_cache_key.get(tenant_id)
        if previous_key and previous_key != key:
            _tenant_settings_cache.pop(previous_key, None)
        _tenant_settings_cache[key] = (time.monotonic() + _TENANT_SETTINGS_CACHE_TTL, dict(values))
        _tenant_settings_cache_key[tenant_id] = key
    return values


def hash_api_key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def new_api_key() -> str:
    return "sp_live_" + secrets.token_urlsafe(36)


def encrypt_tenant_settings(values: dict[str, Any]) -> str:
    if not settings.TENANT_ENCRYPTION_KEY:
        raise RuntimeError("TENANT_ENCRYPTION_KEY must be configured to save merchant credentials.")
    from cryptography.fernet import Fernet

    return (
        Fernet(settings.TENANT_ENCRYPTION_KEY.encode("ascii"))
        .encrypt(json.dumps(values, separators=(",", ":")).encode("utf-8"))
        .decode("ascii")
    )


def decrypt_tenant_settings(value: str) -> dict[str, Any]:
    if not value:
        return {}
    if not settings.TENANT_ENCRYPTION_KEY:
        raise RuntimeError("TENANT_ENCRYPTION_KEY is required to read merchant credentials.")
    from cryptography.fernet import Fernet

    return json.loads(
        Fernet(settings.TENANT_ENCRYPTION_KEY.encode("ascii")).decrypt(value.encode("ascii"))
    )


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
            values_token = current_tenant_settings.set(
                decrypt_tenant_settings(tenant.encrypted_settings)
            )
        yield
    finally:
        current_tenant_settings.reset(values_token)
        current_tenant_id.reset(token)
