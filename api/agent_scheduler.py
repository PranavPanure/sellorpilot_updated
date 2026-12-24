"""Periodic proactive inventory and Instagram catalog synchronization."""
import asyncio
import json
import logging
import re

from cryptography.fernet import InvalidToken

from core.config import settings
from core.meta import MetaProviderError, meta_cloud
from core.schemas import Event
from core.time import utcnow
from core.tenants import activate_tenant
from db.tenant_scope import current_tenant_id
from db.tenant_models import TenantORM
from db.agent_models import WebhookOutboxORM
from db.base import SessionLocal
from db.inventory_models import InventoryAlertORM, InventoryItemORM, ProductORM

logger = logging.getLogger(__name__)

# Tenants whose encrypted_settings cannot be decrypted with the configured
# TENANT_ENCRYPTION_KEY, usually because they were written under an older key. The sweep
# cannot do anything for them, and logging a full traceback for each one every 60 seconds
# buries real errors - that noise once hid a Telegram routing line during debugging. Warn
# once per tenant instead, and keep attempting, so a repaired tenant recovers by itself.
_undecryptable_tenants: set[str] = set()


def _normalize_sku(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def sync_instagram_media(media: list[dict], session_factory=SessionLocal) -> int:
    """Match Instagram caption hashtags like #SKU to product IDs and mark posts live."""
    tagged = set()
    for item in media:
        caption = item.get("caption") or ""
        for tag in re.findall(r"(?<!\w)#([A-Za-z0-9_-]+)", caption):
            tagged.add(_normalize_sku(tag))
    matched = 0
    with session_factory() as db:
        products = db.query(ProductORM).filter(ProductORM.is_active.is_(True)).all()
        for product in products:
            if _normalize_sku(product.id) not in tagged:
                continue
            stock = db.query(InventoryItemORM).filter_by(product_id=product.id).first()
            if not stock:
                continue
            matched += 1
            stock.posted_on_instagram = True
            if stock.quantity == 0 and not db.query(InventoryAlertORM).filter_by(
                    product_id=product.id, type="posted_but_out_of_stock", resolved=False).first():
                db.add(InventoryAlertORM(product_id=product.id, type="posted_but_out_of_stock",
                    message=f"{product.name} is posted on Instagram but has no stock.", resolved=False, created_at=utcnow()))
        db.commit()
    return matched


def _sweep_and_dispatch_inventory(app) -> int:
    with SessionLocal() as db:
        for stock in db.query(InventoryItemORM).all():
            product = db.query(ProductORM).filter_by(id=stock.product_id, is_active=True).first()
            if not product:
                continue
            target_type = "posted_but_out_of_stock" if stock.quantity == 0 and stock.posted_on_instagram else (
                "low_stock" if 0 < stock.quantity <= stock.low_stock_threshold else None)
            if target_type and not db.query(InventoryAlertORM).filter_by(
                    product_id=stock.product_id, type=target_type, resolved=False).first():
                db.add(InventoryAlertORM(product_id=stock.product_id, type=target_type,
                    message=(f"{product.name} is posted on Instagram but has no stock." if target_type == "posted_but_out_of_stock"
                             else f"{product.name} has {stock.quantity} units remaining."),
                    resolved=False, created_at=utcnow()))
            if stock.quantity > stock.low_stock_threshold:
                for alert in db.query(InventoryAlertORM).filter(
                    InventoryAlertORM.product_id == stock.product_id,
                    InventoryAlertORM.type == "low_stock", InventoryAlertORM.resolved.is_(False)).all():
                    alert.resolved = True
                    alert.resolved_at = utcnow()
        db.commit()

        pending = db.query(InventoryAlertORM).filter(
            InventoryAlertORM.resolved.is_(False), InventoryAlertORM.dispatched_at.is_(None)).all()
        count = 0
        for alert in pending:
            action = app.state.orchestrator.process_event(Event(type="low_stock", payload={"product_id": alert.product_id}))
            if action.escalate:
                db.add(WebhookOutboxORM(event_key=f"inventory-alert:{alert.id}",
                    event_type="seller_escalation", payload=json.dumps({
                        "conversation_id": None, "message_id": f"inventory-{alert.id}",
                        "reason": action.escalation_reason or action.response_text,
                    })))
            alert.dispatched_at = utcnow()
            count += 1
        db.commit()
        return count


async def agent_scheduler(app) -> None:
    last_instagram_poll = 0.0
    last_retention_sweep = 0.0
    while True:
        await asyncio.sleep(60)
        now = asyncio.get_running_loop().time()
        all_tenants_token = current_tenant_id.set("*")
        try:
            with SessionLocal() as db:
                tenant_ids = [row.id for row in db.query(TenantORM.id).all()]
        finally:
            current_tenant_id.reset(all_tenants_token)
        for tenant_id in tenant_ids:
            poll_instagram = now - last_instagram_poll >= settings.INSTAGRAM_POLL_SECONDS
            run_retention = now - last_retention_sweep >= 86400
            try:
                await asyncio.to_thread(_run_tenant_sweep, app, tenant_id, poll_instagram,
                                        settings.CUSTOMER_DATA_RETENTION_DAYS if run_retention else 0)
            except MetaProviderError:
                logger.info("Instagram sync unavailable for tenant %s.", tenant_id)
            except InvalidToken:
                # Settings written under a different TENANT_ENCRYPTION_KEY. Nothing the
                # sweep can fix, so say it once rather than every cycle.
                if tenant_id not in _undecryptable_tenants:
                    _undecryptable_tenants.add(tenant_id)
                    logger.warning(
                        "Skipping tenant %s: its stored settings cannot be decrypted with the "
                        "configured TENANT_ENCRYPTION_KEY. Re-save that tenant's settings to "
                        "restore it. This is logged once per tenant.",
                        tenant_id,
                    )
            except Exception:
                logger.exception("Tenant agent sweep failed for tenant %s.", tenant_id)
            else:
                # Decryption works again, so report the recovery and resume normal logging.
                if tenant_id in _undecryptable_tenants:
                    _undecryptable_tenants.discard(tenant_id)
                    logger.info("Tenant %s decrypts again; resuming sweeps.", tenant_id)
        if now - last_instagram_poll >= settings.INSTAGRAM_POLL_SECONDS:
            last_instagram_poll = now
        if now - last_retention_sweep >= 86400:
            last_retention_sweep = now


def _run_tenant_sweep(app, tenant_id: str, poll_instagram: bool, retention_days: int = 0) -> None:
    with SessionLocal() as db, activate_tenant(db, tenant_id):
        _sweep_and_dispatch_inventory(app)
        try:
            from agents.payouts.digest import send_due_digest
            send_due_digest(db)
        except Exception:
            # A digest problem must not stop stock alerts or the retention sweep.
            db.rollback()
            logger.exception("Payout digest failed for tenant %s.", tenant_id)
        if retention_days > 0:
            from api.routes_privacy import anonymize_expired_customer_data
            anonymize_expired_customer_data(db, retention_days)
        if poll_instagram:
            media = meta_cloud.recent_instagram_media()
            sync_instagram_media(media)
        # Scheduled catalog reconciliation for Shopify/WooCommerce providers
        try:
            from agents.inventory.factory import get_inventory_service_for_tenant
            from agents.inventory.shopify_provider import ShopifyInventoryService
            from agents.inventory.woocommerce_provider import WooCommerceInventoryService
            service = get_inventory_service_for_tenant(tenant_id, db=db)
            if isinstance(service, (ShopifyInventoryService, WooCommerceInventoryService)):
                service.reconcile_catalog()
        except Exception as exc:
            logger.warning("Scheduled catalog reconciliation failed for tenant %s: %s", tenant_id, exc)
