"""Inventory Service Factory for Multi-Tenant Provider Resolution.

Resolves the configured InventoryService provider for a tenant:
- SQLite (Local standalone database)
- Shopify (Synced local catalog + remote Shopify Admin REST API)
- WooCommerce (Synced local catalog + remote WooCommerce REST API v3)
"""

from __future__ import annotations

import logging
from typing import Callable

from sqlalchemy.orm import Session

from agents.inventory.service import SQLiteInventoryService
from agents.inventory.shopify_provider import ShopifyClient, ShopifyInventoryService
from agents.inventory.woocommerce_provider import WooCommerceClient, WooCommerceInventoryService
from core.interfaces import InventoryService
from core.config import settings
from core.mocks import MockInventoryService
from core.tenants import decrypt_tenant_settings
from db.base import SessionLocal
from db.tenant_models import TenantORM

logger = logging.getLogger(__name__)


def get_inventory_service_for_tenant(
    tenant_id: str = "default",
    session_factory: Callable[[], Session] | None = None,
    db: Session | None = None,
) -> InventoryService:
    """Resolve and instantiate the InventoryService provider configured for a tenant."""
    factory = session_factory or SessionLocal

    def _resolve_from_db(session: Session) -> InventoryService:
        tenant = session.query(TenantORM).filter_by(id=tenant_id).first()
        if not tenant or not tenant.encrypted_settings:
            if settings.USE_MOCKS and tenant_id == settings.TENANT_ID:
                return MockInventoryService()
            return SQLiteInventoryService(session_factory=factory)

        try:
            settings_dict = decrypt_tenant_settings(tenant.encrypted_settings)
        except Exception as exc:
            logger.warning("Could not decrypt settings for tenant %s: %s", tenant_id, exc)
            return SQLiteInventoryService(session_factory=factory)

        provider = settings_dict.get("inventory_provider", "sqlite").lower()

        if settings.USE_MOCKS and tenant_id == settings.TENANT_ID and provider == "sqlite":
            return MockInventoryService()

        if provider == "shopify":
            shop_domain = (
                settings_dict.get("shopify_shop_domain")
                or getattr(tenant, "shopify_shop_domain", "")
                or "default.myshopify.com"
            )
            access_token = settings_dict.get("shopify_access_token", "")
            shopify_client = ShopifyClient(shop_domain=shop_domain, access_token=access_token)
            return ShopifyInventoryService(
                tenant_id=tenant_id, session_factory=factory, client=shopify_client
            )

        if provider == "woocommerce":
            store_url = settings_dict.get("woocommerce_url", "https://example.com")
            ck = settings_dict.get("woocommerce_consumer_key", "")
            cs = settings_dict.get("woocommerce_consumer_secret", "")
            woo_client = WooCommerceClient(store_url=store_url, consumer_key=ck, consumer_secret=cs)
            return WooCommerceInventoryService(
                tenant_id=tenant_id, session_factory=factory, client=woo_client
            )

        return SQLiteInventoryService(session_factory=factory)

    if db is not None:
        return _resolve_from_db(db)

    with factory() as session:
        return _resolve_from_db(session)
