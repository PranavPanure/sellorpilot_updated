"""Platform tenant provisioning and tenant-owned encrypted configuration."""

import secrets
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from core.config import settings
from core.security import require_owner_access, require_seller_access
from core.tenants import (
    encrypt_tenant_settings,
    hash_api_key,
    invalidate_tenant_settings_cache,
    new_api_key,
)
from core.passwords import hash_password
from db.base import get_db
from db.tenant_models import MembershipORM, TenantORM, UserORM
from db.tenant_scope import current_tenant_id

router = APIRouter(tags=["tenants"])
TENANT_SETTING_KEYS = {
    "store_name",
    "store_description",
    "store_product_label",
    "store_currency",
    "store_locale",
    "store_checkout_url",
    "brand_voice_captions",
    "meta_access_token",
    "meta_whatsapp_phone_number_id",
    "meta_instagram_page_id",
    "meta_graph_api_version",
    "razorpay_key_id",
    "razorpay_key_secret",
    "razorpay_webhook_secret",
    "shiprocket_email",
    "shiprocket_password",
    "shiprocket_pickup_location",
    "smtp_host",
    "smtp_port",
    "smtp_username",
    "smtp_password",
    "smtp_from_email",
    "seller_alert_email",
    "seller_whatsapp_number",
    "seller_telegram_chat_id",
    "whatsapp_approved_template",
    "whatsapp_template_language",
    "hinglish_map",
    "typo_map",
    "telegram_bot_token",
    "telegram_bot_username",
    "telegram_secret_token",
}
TENANT_SETTING_MAP = {key: key.upper() for key in TENANT_SETTING_KEYS}


class TenantProvisionPayload(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    slug: str = Field(min_length=3, max_length=80, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    owner_email: str = Field(min_length=3, max_length=255, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    owner_password: str = Field(min_length=12, max_length=256)
    settings: dict = Field(default_factory=dict)


class TenantSettingsPayload(BaseModel):
    settings: dict


def _platform_admin(x_platform_admin_key: str | None) -> None:
    if not settings.PLATFORM_ADMIN_TOKEN:
        raise HTTPException(
            status_code=503, detail="Platform tenant provisioning is not configured."
        )
    if not x_platform_admin_key or not secrets.compare_digest(
        x_platform_admin_key, settings.PLATFORM_ADMIN_TOKEN
    ):
        raise HTTPException(
            status_code=401, detail="Platform administration authentication required."
        )


@router.post("/platform/tenants", status_code=201)
def create_tenant(
    payload: TenantProvisionPayload,
    x_platform_admin_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> dict:
    _platform_admin(x_platform_admin_key)
    if not settings.TENANT_ENCRYPTION_KEY:
        raise HTTPException(status_code=503, detail="Tenant encryption is not configured.")
    if set(payload.settings) - TENANT_SETTING_KEYS:
        raise HTTPException(status_code=422, detail="Unsupported tenant setting supplied.")
    if db.query(TenantORM).filter_by(slug=payload.slug).first():
        raise HTTPException(status_code=409, detail="Tenant slug already exists.")
    email = str(payload.owner_email).lower()
    user = db.query(UserORM).filter_by(email=email).first()
    if user:
        raise HTTPException(status_code=409, detail="Owner email already has an account.")
    values = {TENANT_SETTING_MAP[key]: value for key, value in payload.settings.items()}
    api_key = new_api_key()
    tenant = TenantORM(
        id=payload.slug,
        slug=payload.slug,
        name=payload.name.strip(),
        api_key_hash=hash_api_key(api_key),
        encrypted_settings=encrypt_tenant_settings(values),
        meta_phone_number_id=values.get("META_WHATSAPP_PHONE_NUMBER_ID"),
        meta_page_id=values.get("META_INSTAGRAM_PAGE_ID"),
    )
    password_hash = hash_password(payload.owner_password)
    db.add(tenant)
    db.flush()
    db.add(UserORM(email=email, password_hash=password_hash))
    db.flush()
    owner = db.query(UserORM).filter_by(email=email).one()
    db.add(MembershipORM(tenant_id=tenant.id, user_id=owner.id, role="owner"))
    db.commit()
    invalidate_tenant_settings_cache(tenant.id)
    return {
        "tenant_id": tenant.id,
        "api_key": api_key,
        "owner_email": email,
        "message": "Save this API key securely; it will not be returned again.",
    }


@router.get("/tenant/settings", dependencies=[Depends(require_seller_access)])
def get_tenant_settings(request: Request, db: Session = Depends(get_db)) -> dict:
    tenant_id = current_tenant_id.get()
    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    from core.tenants import decrypt_tenant_settings

    values = decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
    return {
        "tenant_id": tenant_id,
        "name": tenant.name,
        "configured": {key.lower(): bool(value) for key, value in values.items()},
        "meta_phone_number_id": tenant.meta_phone_number_id,
        "meta_page_id": tenant.meta_page_id,
    }


@router.put("/tenant/settings", dependencies=[Depends(require_owner_access)])
def update_tenant_settings(payload: TenantSettingsPayload, db: Session = Depends(get_db)) -> dict:
    if not settings.TENANT_ENCRYPTION_KEY:
        raise HTTPException(status_code=503, detail="Tenant encryption is not configured.")
    if set(payload.settings) - TENANT_SETTING_KEYS:
        raise HTTPException(status_code=422, detail="Unsupported tenant setting supplied.")
    tenant_id = current_tenant_id.get()
    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    from core.tenants import decrypt_tenant_settings

    values = decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
    values.update({TENANT_SETTING_MAP[key]: value for key, value in payload.settings.items()})
    tenant.encrypted_settings = encrypt_tenant_settings(values)
    tenant.meta_phone_number_id = values.get("META_WHATSAPP_PHONE_NUMBER_ID")
    tenant.meta_page_id = values.get("META_INSTAGRAM_PAGE_ID")
    db.commit()
    invalidate_tenant_settings_cache(tenant_id)

    from core.audit import log_audit_event

    log_audit_event(
        db,
        action="settings:update",
        target_type="tenant_settings",
        target_id=tenant_id,
        details={"updated_keys": sorted(payload.settings)},
        commit=True,
    )
    return {"updated": sorted(payload.settings), "tenant_id": tenant_id}


class MemberPayload(BaseModel):
    email: str = Field(min_length=3, max_length=255, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    role: str = Field(default="staff", pattern=r"^(owner|admin|staff|viewer)$")
    password: str | None = Field(default=None, min_length=12, max_length=256)


class UpdateRolePayload(BaseModel):
    role: str = Field(pattern=r"^(owner|admin|staff|viewer)$")


@router.get("/tenant/members", dependencies=[Depends(require_seller_access)])
def list_tenant_members(db: Session = Depends(get_db)) -> dict:
    tenant_id = current_tenant_id.get()
    memberships = db.query(MembershipORM).filter_by(tenant_id=tenant_id).all()
    members = []
    for m in memberships:
        user = db.query(UserORM).filter_by(id=m.user_id).first()
        if user:
            members.append(
                {
                    "user_id": user.id,
                    "email": user.email,
                    "role": m.role,
                    "created_at": user.created_at.isoformat()
                    if hasattr(user, "created_at") and user.created_at
                    else None,
                }
            )
    return {"tenant_id": tenant_id, "members": members}


@router.post("/tenant/members", status_code=201)
def add_tenant_member(
    payload: MemberPayload,
    request: Request,
    seller: dict = Depends(require_owner_access),
    db: Session = Depends(get_db),
) -> dict:
    tenant_id = current_tenant_id.get()
    email = payload.email.lower().strip()
    user = db.query(UserORM).filter_by(email=email).first()
    if not user:
        if not payload.password:
            raise HTTPException(
                status_code=422, detail="Password is required to create a new user account."
            )
        user = UserORM(email=email, password_hash=hash_password(payload.password))
        db.add(user)
        db.flush()

    existing_membership = (
        db.query(MembershipORM).filter_by(tenant_id=tenant_id, user_id=user.id).first()
    )
    if existing_membership:
        raise HTTPException(status_code=409, detail="User is already a member of this store.")

    membership = MembershipORM(tenant_id=tenant_id, user_id=user.id, role=payload.role)
    db.add(membership)
    db.commit()

    from core.audit import log_audit_event

    log_audit_event(
        db,
        action="user:add",
        target_type="membership",
        target_id=str(user.id),
        details={"email": email, "role": payload.role},
        actor=seller,
        request=request,
        commit=True,
    )
    return {"user_id": user.id, "email": email, "role": payload.role, "tenant_id": tenant_id}


@router.put("/tenant/members/{user_id}/role")
def update_member_role(
    user_id: int,
    payload: UpdateRolePayload,
    request: Request,
    seller: dict = Depends(require_owner_access),
    db: Session = Depends(get_db),
) -> dict:
    tenant_id = current_tenant_id.get()
    membership = db.query(MembershipORM).filter_by(tenant_id=tenant_id, user_id=user_id).first()
    if not membership:
        raise HTTPException(status_code=404, detail="Member not found in this store.")

    old_role = membership.role
    membership.role = payload.role
    db.commit()

    from core.audit import log_audit_event

    log_audit_event(
        db,
        action="user:role_update",
        target_type="membership",
        target_id=str(user_id),
        details={"old_role": old_role, "new_role": payload.role},
        actor=seller,
        request=request,
        commit=True,
    )
    return {"user_id": user_id, "role": payload.role, "tenant_id": tenant_id}


@router.delete("/tenant/members/{user_id}")
def remove_tenant_member(
    user_id: int,
    request: Request,
    seller: dict = Depends(require_owner_access),
    db: Session = Depends(get_db),
) -> dict:
    tenant_id = current_tenant_id.get()
    if seller.get("user_id") == user_id:
        raise HTTPException(status_code=400, detail="Cannot remove your own store ownership.")

    membership = db.query(MembershipORM).filter_by(tenant_id=tenant_id, user_id=user_id).first()
    if not membership:
        raise HTTPException(status_code=404, detail="Member not found in this store.")

    db.delete(membership)
    db.commit()

    from core.audit import log_audit_event

    log_audit_event(
        db,
        action="user:remove",
        target_type="membership",
        target_id=str(user_id),
        details={"user_id": user_id},
        actor=seller,
        request=request,
        commit=True,
    )
    return {"removed": True, "user_id": user_id, "tenant_id": tenant_id}
