"""WooCommerce integration, webhook handling, and catalog synchronization endpoints.

Endpoints:
- GET /integrations/woocommerce/install: Return setup guidance and parameters
- POST /integrations/woocommerce/connect: Connect WooCommerce store with credentials, test & reconcile
- GET /integrations/woocommerce/status: Retrieve connection status and catalog statistics
- POST /integrations/woocommerce/disconnect: Disconnect WooCommerce and revert to local database
- POST /integrations/woocommerce/reconcile: Trigger on-demand catalog & stock reconciliation
- POST /webhooks/woocommerce/{tenant_id}: HMAC-authenticated webhook ingestion for WooCommerce
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from agents.inventory.factory import get_inventory_service_for_tenant
from agents.inventory.woocommerce_provider import WooCommerceInventoryService
from core.config import settings
from core.security import require_owner_access, require_seller_access
from core.tenants import activate_tenant, decrypt_tenant_settings, encrypt_tenant_settings, tenant_setting
from core.time import utcnow
from db.agent_models import WebhookOutboxORM
from db.base import get_db
from db.tenant_models import TenantORM
from db.tenant_scope import current_tenant_id
from core.queue import WebhookJob, webhook_queue

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/integrations/woocommerce", tags=["woocommerce-integration"])
webhook_router = APIRouter(prefix="/webhooks/woocommerce", tags=["woocommerce-webhooks"])


class WooCommerceConnectPayload(BaseModel):
    store_url: str = Field(..., description="WooCommerce store base URL (e.g. https://store.example.com)")
    consumer_key: str = Field(..., description="WooCommerce REST API Consumer Key (ck_...)")
    consumer_secret: str = Field(..., description="WooCommerce REST API Consumer Secret (cs_...)")
    webhook_secret: str | None = Field(default=None, description="Shared secret for webhook HMAC verification")


def verify_woocommerce_webhook_hmac(raw_body: bytes, provided_signature: str, webhook_secret: str) -> bool:
    """Verify WooCommerce webhook HMAC header (Base64-encoded HMAC-SHA256)."""
    if not provided_signature or not webhook_secret:
        return False
    digest = hmac.new(webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).digest()
    calculated_signature = base64.b64encode(digest).decode("utf-8")
    return hmac.compare_digest(provided_signature.strip(), calculated_signature.strip())


@router.get("/install")
def woocommerce_install_info(
    seller: dict[str, Any] = Depends(require_owner_access),
) -> dict[str, Any]:
    """Return WooCommerce integration instructions and required API scopes."""
    tenant_id = seller.get("tenant_id") or current_tenant_id.get()
    return {
        "platform": "woocommerce",
        "tenant_id": tenant_id,
        "instructions": (
            "Generate a REST API Key in WooCommerce Admin -> Settings -> Advanced -> REST API with Read/Write permissions. "
            "Then POST to /integrations/woocommerce/connect with your store_url, consumer_key, consumer_secret, and webhook_secret."
        ),
        "required_permissions": "read_write",
        "webhook_url": f"/webhooks/woocommerce/{tenant_id}",
    }


@router.post("/connect")
def woocommerce_connect(
    payload: WooCommerceConnectPayload,
    db: Session = Depends(get_db),
    seller: dict[str, Any] = Depends(require_owner_access),
) -> dict[str, Any]:
    """Validate WooCommerce store URL and credentials, store encrypted, and run initial catalog sync."""
    clean_url = payload.store_url.strip().rstrip("/")
    parsed = urlparse(clean_url)
    if not parsed.scheme or not parsed.netloc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid store_url. Must include scheme (e.g. https://mystore.example.com).",
        )

    tenant_id = seller.get("tenant_id") or current_tenant_id.get()
    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found.")

    existing_settings = decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}

    existing_settings["woocommerce_url"] = clean_url
    existing_settings["woocommerce_consumer_key"] = payload.consumer_key.strip()
    existing_settings["woocommerce_consumer_secret"] = payload.consumer_secret.strip()
    existing_settings["woocommerce_webhook_secret"] = (payload.webhook_secret or payload.consumer_secret).strip()
    existing_settings["inventory_provider"] = "woocommerce"

    tenant.encrypted_settings = encrypt_tenant_settings(existing_settings)
    db.commit()

    # Initial catalog reconciliation
    with activate_tenant(db, tenant_id):
        service = get_inventory_service_for_tenant(tenant_id, db=db)
        reconcile_res = service.reconcile_catalog()

    return {
        "status": "connected",
        "store_url": clean_url,
        "inventory_provider": "woocommerce",
        "reconciliation": reconcile_res,
    }


@router.get("/status")
def woocommerce_status(
    seller: dict[str, Any] = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Retrieve WooCommerce connection status and synced catalog statistics."""
    tenant_id = seller.get("tenant_id") or current_tenant_id.get()
    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found.")

    settings_dict = decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
    is_connected = bool(settings_dict.get("woocommerce_consumer_key") and settings_dict.get("woocommerce_url"))
    service = get_inventory_service_for_tenant(tenant_id, db=db)
    products = service.find_products("")

    return {
        "connected": is_connected,
        "store_url": settings_dict.get("woocommerce_url"),
        "inventory_provider": settings_dict.get("inventory_provider", "sqlite"),
        "synced_products_count": len(products),
    }


@router.post("/disconnect")
def woocommerce_disconnect(
    seller: dict[str, Any] = Depends(require_owner_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Disconnect WooCommerce store and revert inventory provider to local database."""
    tenant_id = seller.get("tenant_id") or current_tenant_id.get()
    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found.")

    settings_dict = decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
    settings_dict.pop("woocommerce_url", None)
    settings_dict.pop("woocommerce_consumer_key", None)
    settings_dict.pop("woocommerce_consumer_secret", None)
    settings_dict.pop("woocommerce_webhook_secret", None)
    settings_dict["inventory_provider"] = "sqlite"

    tenant.encrypted_settings = encrypt_tenant_settings(settings_dict)
    db.commit()

    return {"status": "disconnected", "inventory_provider": "sqlite"}


@router.post("/reconcile")
def woocommerce_reconcile(
    seller: dict[str, Any] = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Trigger on-demand catalog and stock reconciliation from WooCommerce."""
    tenant_id = seller.get("tenant_id") or current_tenant_id.get()
    with activate_tenant(db, tenant_id):
        service = get_inventory_service_for_tenant(tenant_id, db=db)
        if not isinstance(service, WooCommerceInventoryService):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="WooCommerce integration is not active for this tenant.",
            )
        result = service.reconcile_catalog()
    return result


@webhook_router.post("/{tenant_id}")
async def woocommerce_webhook_ingest(
    tenant_id: str,
    request: Request,
    db: Session = Depends(get_db),
    x_wc_webhook_signature: str | None = Header(default=None, alias="X-WC-Webhook-Signature"),
    x_wc_webhook_topic: str | None = Header(default=None, alias="X-WC-Webhook-Topic"),
    x_wc_webhook_id: str | None = Header(default=None, alias="X-WC-Webhook-ID"),
    x_wc_webhook_resource: str | None = Header(default=None, alias="X-WC-Webhook-Resource"),
    x_wc_webhook_event: str | None = Header(default=None, alias="X-WC-Webhook-Event"),
) -> dict[str, Any]:
    """Ingest, authenticate, deduplicate, and process inbound WooCommerce webhooks."""
    raw_body = await request.body()
    if not raw_body:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty webhook body.")

    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found.")

    settings_dict = decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
    secret = (
        settings_dict.get("woocommerce_webhook_secret")
        or settings_dict.get("woocommerce_consumer_secret")
        or tenant_setting("WOOCOMMERCE_WEBHOOK_SECRET")
        or getattr(settings, "WOOCOMMERCE_WEBHOOK_SECRET", "test_woo_secret")
    )

    # Verify HMAC signature
    if not x_wc_webhook_signature or not verify_woocommerce_webhook_hmac(raw_body, x_wc_webhook_signature, secret):
        logger.warning("WooCommerce webhook HMAC authentication failed for tenant %s", tenant_id)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid WooCommerce webhook HMAC signature.")

    # Deduplication using WebhookOutboxORM
    webhook_id = x_wc_webhook_id or hashlib.sha256(raw_body).hexdigest()
    dedup_key = f"woocommerce-webhook:{tenant_id}:{webhook_id}"
    existing = db.query(WebhookOutboxORM).filter_by(event_key=dedup_key).first()
    if existing:
        return {"status": "already_processed", "webhook_id": webhook_id}

    db.add(
        WebhookOutboxORM(
            event_key=dedup_key,
            event_type="woocommerce_webhook",
            payload=raw_body.decode("utf-8", "ignore")[:1000],
        )
    )
    db.commit()

    topic = x_wc_webhook_topic or f"{x_wc_webhook_resource or 'product'}.{x_wc_webhook_event or 'updated'}"
    job = WebhookJob(
        event_type="woocommerce_webhook",
        tenant_id=tenant_id,
        payload=raw_body.decode("utf-8", "ignore"),
        headers={
            "x-wc-webhook-topic": topic,
            "x-wc-webhook-id": webhook_id,
        },
    )
    job_id = webhook_queue.enqueue(job)

    return {"status": "queued", "job_id": job_id, "topic": topic, "webhook_id": webhook_id}
