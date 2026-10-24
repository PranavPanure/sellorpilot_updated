"""Shopify OAuth installation, webhook handling, and catalog synchronization endpoints.

Endpoints:
- GET /integrations/shopify/install: Generate OAuth authorization URL with CSRF state nonce
- GET /integrations/shopify/callback: Verify HMAC, exchange code for access token, store encrypted
- GET /integrations/shopify/status: Retrieve connection status and synchronization summary
- POST /integrations/shopify/disconnect: Revoke credentials and revert to local inventory
- POST /integrations/shopify/reconcile: Trigger on-demand catalog & stock reconciliation
- POST /webhooks/shopify/{tenant_id}: HMAC-authenticated webhook ingestion for real-time sync
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
from typing import Any
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

from agents.inventory.factory import get_inventory_service_for_tenant
from agents.inventory.shopify_provider import ShopifyInventoryService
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

router = APIRouter(prefix="/integrations/shopify", tags=["shopify-integration"])
webhook_router = APIRouter(prefix="/webhooks/shopify", tags=["shopify-webhooks"])

SHOP_DOMAIN_REGEX = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9\-]*\.myshopify\.com$")
OAUTH_STATES: dict[str, dict[str, Any]] = {}


def verify_shopify_oauth_hmac(query_params: dict[str, str], api_secret: str) -> bool:
    """Verify Shopify OAuth callback HMAC signature using SHA256."""
    provided_hmac = query_params.get("hmac", "")
    if not provided_hmac or not api_secret:
        return False

    # Extract all parameters except 'hmac' and 'signature'
    filtered_pairs = [
        (k, v) for k, v in query_params.items() if k not in ("hmac", "signature")
    ]
    # Sort lexicographically by key
    filtered_pairs.sort(key=lambda x: x[0])
    # Build query string with unquoted & and =
    message = "&".join(f"{k}={v}" for k, v in filtered_pairs).encode("utf-8")
    calculated_hmac = hmac.new(api_secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided_hmac, calculated_hmac)


def verify_shopify_webhook_hmac(raw_body: bytes, provided_hmac: str, webhook_secret: str) -> bool:
    """Verify Shopify webhook HMAC header (Base64-encoded HMAC-SHA256)."""
    if not provided_hmac or not webhook_secret:
        return False
    digest = hmac.new(webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).digest()
    calculated_hmac = base64.b64encode(digest).decode("utf-8")
    return hmac.compare_digest(provided_hmac.strip(), calculated_hmac.strip())


@router.get("/install")
def shopify_oauth_install(
    request: Request,
    shop: str = Query(..., description="Shopify store domain (e.g. store.myshopify.com)"),
    db: Session = Depends(get_db),
    seller: dict[str, Any] = Depends(require_owner_access),
) -> dict[str, Any]:
    """Validate shop domain and generate Shopify OAuth install URL with CSRF state nonce."""
    clean_shop = shop.strip().lower()
    if not SHOP_DOMAIN_REGEX.match(clean_shop):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Shopify shop domain. Must match pattern 'your-store.myshopify.com'.",
        )

    tenant_id = seller.get("tenant_id") or current_tenant_id.get()
    state_nonce = secrets.token_urlsafe(24)
    OAUTH_STATES[state_nonce] = {
        "tenant_id": tenant_id,
        "shop": clean_shop,
        "created_at": utcnow().isoformat(),
    }

    api_key = tenant_setting("SHOPIFY_API_KEY") or getattr(settings, "SHOPIFY_API_KEY", "test_shopify_key")
    scopes = "read_products,write_products,read_inventory,write_inventory,read_orders,write_orders"
    redirect_uri = f"{str(request.base_url).rstrip('/')}/integrations/shopify/callback"

    params = {
        "client_id": api_key,
        "scope": scopes,
        "redirect_uri": redirect_uri,
        "state": state_nonce,
    }
    install_url = f"https://{clean_shop}/admin/oauth/authorize?{urlencode(params)}"
    return {
        "install_url": install_url,
        "shop": clean_shop,
        "state": state_nonce,
    }


@router.get("/callback")
def shopify_oauth_callback(
    request: Request,
    code: str = Query(..., description="Authorization code from Shopify"),
    shop: str = Query(..., description="Shopify domain"),
    state: str = Query(..., description="CSRF state nonce"),
    hmac_val: str = Query(..., alias="hmac"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Verify callback HMAC, exchange code for permanent access token, and trigger sync."""
    clean_shop = shop.strip().lower()
    state_record = OAUTH_STATES.pop(state, None)
    if not state_record or state_record.get("shop") != clean_shop:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired OAuth state nonce.")

    tenant_id = state_record["tenant_id"]

    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found.")

    existing_settings = decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
    api_secret = existing_settings.get("SHOPIFY_API_SECRET") or tenant_setting("SHOPIFY_API_SECRET") or getattr(settings, "SHOPIFY_API_SECRET", "test_shopify_secret")

    raw_query_params = dict(parse_qsl(request.url.query))
    if not verify_shopify_oauth_hmac(raw_query_params, api_secret):
        logger.warning("Shopify OAuth HMAC verification failed for shop %s", clean_shop)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="HMAC validation failed.")

    # Exchange code for access token (mocked in tests / hermetic environments)
    if settings.USE_MOCKS or not getattr(settings, "SHOPIFY_API_KEY", ""):
        access_token = f"shpat_{secrets.token_hex(16)}"
    else:
        import httpx
        api_key = existing_settings.get("SHOPIFY_API_KEY") or tenant_setting("SHOPIFY_API_KEY") or getattr(settings, "SHOPIFY_API_KEY", "")
        token_url = f"https://{clean_shop}/admin/oauth/access_token"
        payload = {"client_id": api_key, "client_secret": api_secret, "code": code}
        resp = httpx.post(token_url, json=payload, timeout=15.0)
        if resp.status_code != 200:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Failed to exchange access token with Shopify.")
        access_token = resp.json().get("access_token")

    # Persist credentials encrypted
    existing_settings["shopify_shop_domain"] = clean_shop
    existing_settings["shopify_access_token"] = access_token
    existing_settings["shopify_webhook_secret"] = api_secret
    existing_settings["inventory_provider"] = "shopify"

    tenant.encrypted_settings = encrypt_tenant_settings(existing_settings)
    tenant.shopify_shop_domain = clean_shop
    db.commit()

    # Initial catalog reconciliation
    with activate_tenant(db, tenant_id):
        service = get_inventory_service_for_tenant(tenant_id, db=db)
        reconcile_res = service.reconcile_catalog()

    return {
        "status": "connected",
        "shop": clean_shop,
        "inventory_provider": "shopify",
        "reconciliation": reconcile_res,
    }


@router.get("/status")
def shopify_status(
    seller: dict[str, Any] = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Retrieve Shopify connection status and current catalog statistics."""
    tenant_id = seller.get("tenant_id") or current_tenant_id.get()
    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found.")

    settings_dict = decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
    is_connected = bool(settings_dict.get("shopify_access_token"))
    service = get_inventory_service_for_tenant(tenant_id, db=db)
    products = service.find_products("")

    return {
        "connected": is_connected,
        "shop_domain": settings_dict.get("shopify_shop_domain") or tenant.shopify_shop_domain,
        "inventory_provider": settings_dict.get("inventory_provider", "sqlite"),
        "synced_products_count": len(products),
    }


@router.post("/disconnect")
def shopify_disconnect(
    seller: dict[str, Any] = Depends(require_owner_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Disconnect Shopify store and revert inventory provider to local database."""
    tenant_id = seller.get("tenant_id") or current_tenant_id.get()
    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found.")

    settings_dict = decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
    settings_dict.pop("shopify_shop_domain", None)
    settings_dict.pop("shopify_access_token", None)
    settings_dict["inventory_provider"] = "sqlite"

    tenant.encrypted_settings = encrypt_tenant_settings(settings_dict)
    tenant.shopify_shop_domain = None
    db.commit()

    return {"status": "disconnected", "inventory_provider": "sqlite"}


@router.post("/reconcile")
def shopify_reconcile(
    seller: dict[str, Any] = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Trigger on-demand catalog and stock reconciliation from Shopify."""
    tenant_id = seller.get("tenant_id") or current_tenant_id.get()
    with activate_tenant(db, tenant_id):
        service = get_inventory_service_for_tenant(tenant_id, db=db)
        if not isinstance(service, ShopifyInventoryService):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Shopify integration is not active for this tenant.",
            )
        result = service.reconcile_catalog()
    return result


@webhook_router.post("/{tenant_id}")
async def shopify_webhook_ingest(
    tenant_id: str,
    request: Request,
    db: Session = Depends(get_db),
    x_shopify_hmac_sha256: str | None = Header(default=None, alias="X-Shopify-Hmac-Sha256"),
    x_shopify_topic: str | None = Header(default=None, alias="X-Shopify-Topic"),
    x_shopify_webhook_id: str | None = Header(default=None, alias="X-Shopify-Webhook-Id"),
) -> dict[str, Any]:
    """Ingest, verify HMAC, deduplicate, and process inbound Shopify webhooks."""
    raw_body = await request.body()
    if not raw_body:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty webhook body.")

    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found.")

    settings_dict = decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
    secret = settings_dict.get("shopify_webhook_secret") or tenant_setting("SHOPIFY_API_SECRET") or getattr(settings, "SHOPIFY_API_SECRET", "test_shopify_secret")

    # Verify HMAC
    if not x_shopify_hmac_sha256 or not verify_shopify_webhook_hmac(raw_body, x_shopify_hmac_sha256, secret):
        logger.warning("Shopify webhook HMAC authentication failed for tenant %s", tenant_id)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Shopify webhook HMAC signature.")

    # Deduplication using WebhookOutboxORM or event record
    webhook_id = x_shopify_webhook_id or hashlib.sha256(raw_body).hexdigest()
    dedup_key = f"shopify-webhook:{tenant_id}:{webhook_id}"
    existing = db.query(WebhookOutboxORM).filter_by(event_key=dedup_key).first()
    if existing:
        return {"status": "already_processed", "webhook_id": webhook_id}

    # Record webhook receipt
    db.add(
        WebhookOutboxORM(
            event_key=dedup_key,
            event_type="shopify_webhook",
            payload=raw_body.decode("utf-8", "ignore")[:1000],
        )
    )
    db.commit()

    topic = x_shopify_topic or ""
    job = WebhookJob(
        event_type="shopify_webhook",
        tenant_id=tenant_id,
        payload=raw_body.decode("utf-8", "ignore"),
        headers={
            "x-shopify-topic": topic,
            "x-shopify-webhook-id": webhook_id,
        },
    )
    job_id = webhook_queue.enqueue(job)

    return {"status": "queued", "job_id": job_id, "topic": topic, "webhook_id": webhook_id}
