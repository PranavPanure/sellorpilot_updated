"""Seller authentication for human sessions and existing machine API keys."""
from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta

from fastapi import Cookie, Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session

from core.config import settings
from core.tenants import hash_api_key
from core.time import utcnow
from db.base import get_db
from db.tenant_models import AuthSessionORM, MembershipORM, TenantORM


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def authenticate_tenant(db: Session, tenant_id: str, supplied: str) -> bool:
    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    if tenant and tenant.api_key_hash and secrets.compare_digest(hash_api_key(supplied), tenant.api_key_hash):
        return True
    # Kept for backwards-compatible machine clients; the browser no longer asks
    # for or persists this platform-wide credential.
    if tenant_id == "default" and settings.SELLER_API_TOKEN:
        return secrets.compare_digest(supplied, settings.SELLER_API_TOKEN)
    return False


def renew_session(db: Session, session: AuthSessionORM) -> None:
    """Slide a live session forward as it is used, under a fixed ceiling.

    Without this a session died a fixed time after login however hard you were
    working. The ceiling is measured from created_at, so a stolen cookie cannot
    be kept alive indefinitely just by using it.
    """
    now = utcnow()
    ceiling = session.created_at + timedelta(hours=settings.SESSION_MAX_HOURS)
    target = min(now + timedelta(minutes=settings.SESSION_IDLE_MINUTES), ceiling)
    if (target - session.expires_at).total_seconds() < settings.SESSION_RENEW_AFTER_SECONDS:
        return
    session.expires_at = target
    db.add(session)
    db.commit()


def require_seller_access(
    request: Request,
    authorization: str | None = Header(default=None),
    seller_session: str | None = Cookie(default=None, alias="seller_session"),
    seller_csrf: str | None = Cookie(default=None, alias="seller_csrf"),
    csrf_header: str | None = Header(default=None, alias="X-CSRF-Token"),
    db: Session = Depends(get_db),
) -> dict[str, str | int]:
    tenant_id = request.headers.get("x-tenant-id", settings.TENANT_ID)
    auth_str = authorization if isinstance(authorization, str) else None
    session_token = seller_session if isinstance(seller_session, str) else None
    csrf_cookie = seller_csrf if isinstance(seller_csrf, str) else None
    csrf_head = csrf_header if isinstance(csrf_header, str) else None

    bearer = auth_str.removeprefix("Bearer ") if auth_str and auth_str.startswith("Bearer ") else ""
    if bearer and authenticate_tenant(db, tenant_id, bearer):
        request.state.seller = {"tenant_id": tenant_id, "role": "owner", "auth_type": "api_key"}
        return request.state.seller

    if session_token:
        session = db.query(AuthSessionORM).filter_by(token_hash=_digest(session_token), tenant_id=tenant_id).first()
        if session and session.revoked_at is None and session.expires_at > utcnow():
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                if not csrf_cookie or not csrf_head or not secrets.compare_digest(csrf_cookie, csrf_head) or not secrets.compare_digest(_digest(csrf_head), session.csrf_hash):
                    raise HTTPException(status_code=403, detail="CSRF token is missing or invalid.")
            membership = db.query(MembershipORM).filter_by(tenant_id=tenant_id, user_id=session.user_id).first()
            if membership and membership.role in {"owner", "admin", "staff", "member", "viewer"}:
                renew_session(db, session)
                request.state.seller = {"tenant_id": tenant_id, "user_id": session.user_id,
                                        "role": membership.role, "auth_type": "session"}
                return request.state.seller
        if request.method in {"GET", "HEAD", "OPTIONS"} and authenticate_tenant(db, tenant_id, session_token):
            request.state.seller = {"tenant_id": tenant_id, "role": "owner", "auth_type": "api_key"}
            return request.state.seller
        raise HTTPException(status_code=401, detail="Seller session is invalid or expired.")

    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    if not tenant and tenant_id != "default":
        raise HTTPException(status_code=404, detail="Tenant not found.")
    if not settings.SELLER_API_TOKEN and tenant_id == "default" and not (tenant and tenant.api_key_hash):
        raise HTTPException(status_code=503, detail="Tenant seller access is not configured.")
    raise HTTPException(status_code=401, detail="Seller authentication required.")


ROLE_PERMISSIONS: dict[str, set[str]] = {
    "owner": {
        "privacy:export",
        "privacy:delete",
        "privacy:retention_manage",
        "privacy:retention_read",
        "audit:read",
        "settings:manage",
        "users:manage",
        "billing:manage",
        "messages:reply",
        "orders:write",
        "orders:read",
        "catalog:write",
        "catalog:read",
    },
    "admin": {
        "privacy:export",
        "privacy:delete",
        "privacy:retention_read",
        "audit:read",
        "messages:reply",
        "orders:write",
        "orders:read",
        "catalog:write",
        "catalog:read",
    },
    "staff": {
        "messages:reply",
        "orders:write",
        "orders:read",
        "catalog:read",
    },
    "member": {
        "messages:reply",
        "orders:write",
        "orders:read",
        "catalog:read",
    },
    "viewer": {
        "orders:read",
        "catalog:read",
    },
}


def has_permission(role: str, permission: str) -> bool:
    """Check if a given role possesses the specified granular permission."""
    perms = ROLE_PERMISSIONS.get(role.lower(), set())
    return permission in perms


def require_permission(permission: str):
    """FastAPI dependency enforcing granular role-based access control."""
    def _dependency(seller: dict = Depends(require_seller_access)) -> dict:
        role = str(seller.get("role") or "member").lower()
        if not has_permission(role, permission):
            raise HTTPException(
                status_code=403,
                detail=f"Access forbidden: role '{role}' lacks '{permission}' permission.",
            )
        return seller
    return _dependency


def require_admin_access(seller: dict = Depends(require_seller_access)) -> dict:
    role = str(seller.get("role") or "member").lower()
    if role not in {"owner", "admin"}:
        raise HTTPException(status_code=403, detail="Administrator or owner access is required.")
    return seller


def require_owner_access(seller: dict = Depends(require_seller_access)) -> dict:
    if seller.get("role") != "owner":
        raise HTTPException(status_code=403, detail="Store owner access is required.")
    return seller



def create_auth_session(db: Session, *, tenant_id: str, user_id: int) -> tuple[str, str, AuthSessionORM]:
    from core.passwords import new_session_secret

    token = new_session_secret()
    csrf = new_session_secret()
    session = AuthSessionORM(
        id=secrets.token_hex(24), token_hash=_digest(token), csrf_hash=_digest(csrf),
        tenant_id=tenant_id, user_id=user_id,
        expires_at=utcnow() + timedelta(minutes=settings.SESSION_IDLE_MINUTES),
    )
    db.add(session)
    return token, csrf, session
