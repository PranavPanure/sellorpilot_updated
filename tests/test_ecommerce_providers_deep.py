"""Comprehensive coverage tests for Shopify and WooCommerce providers, factory, and routes."""

from pathlib import Path
import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from agents.inventory.factory import get_inventory_service_for_tenant
from agents.inventory.service import SQLiteInventoryService
from agents.inventory.shopify_provider import ShopifyClient, ShopifyInventoryService
from agents.inventory.woocommerce_provider import WooCommerceClient, WooCommerceInventoryService
from api.main import app
from core.config import settings
from core.tenants import encrypt_tenant_settings, hash_api_key
from core.time import utcnow
from db.base import Base, get_db
from db.inventory_models import ProductORM, ProductVariantORM, InventoryItemORM
from db.tenant_models import MembershipORM, TenantORM, UserORM
from db.tenant_scope import current_tenant_id

if not settings.TENANT_ENCRYPTION_KEY:
    settings.TENANT_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")


@pytest.fixture
def deep_test_db(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    monkeypatch.setattr("db.base.engine", engine)
    monkeypatch.setattr("db.base.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("agents.inventory.service.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("agents.inventory.shopify_provider.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("agents.inventory.woocommerce_provider.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("agents.inventory.factory.SessionLocal", TestingSessionLocal)

    token = current_tenant_id.set("tenant-deep-test")

    db = TestingSessionLocal()
    tenant = TenantORM(
        id="tenant-deep-test",
        name="Deep Test Shop",
        slug="deep-test-shop",
        api_key_hash=hash_api_key("deep_test_key"),
        encrypted_settings=encrypt_tenant_settings({
            "SHOPIFY_API_KEY": "deep_key",
            "SHOPIFY_API_SECRET": "deep_secret",
            "shopify_webhook_secret": "deep_secret",
            "shopify_shop_domain": "deep.myshopify.com",
            "shopify_access_token": "shpat_deep_token",
            "inventory_provider": "shopify",
        }),
        shopify_shop_domain="deep.myshopify.com",
    )
    user = UserORM(id=2, email="deep@test.com", password_hash="hash")
    membership = MembershipORM(tenant_id="tenant-deep-test", user_id=2, role="owner")
    db.add_all([tenant, user, membership])
    db.commit()
    db.close()

    def override_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    yield TestingSessionLocal
    app.dependency_overrides.pop(get_db, None)
    current_tenant_id.reset(token)
    Base.metadata.drop_all(bind=engine)


def test_shopify_client_real_http_calls(monkeypatch):
    """Verify ShopifyClient real HTTP dispatch with mock transport."""
    monkeypatch.setattr(settings, "USE_MOCKS", False)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "products.json" in url:
            return httpx.Response(200, json={"products": [{"id": 12345, "title": "Test Ring", "variants": []}]})
        if "inventory_levels/adjust.json" in url:
            return httpx.Response(200, json={"inventory_level": {"available": 10}})
        if "orders.json" in url:
            return httpx.Response(200, json={"order": {"id": 98765, "total_price": "1450.00"}})
        return httpx.Response(404)

    mock_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = ShopifyClient(
        shop_domain="custom-store.myshopify.com",
        access_token="shpat_live_123",
        http_client=mock_client,
    )

    assert client.base_url == "https://custom-store.myshopify.com/admin/api/2024-01/"
    products = client.get_products()
    assert len(products) == 1
    assert products[0]["id"] == 12345

    adj = client.adjust_inventory(inventory_item_id=555, available_adjustment=-2)
    assert adj["inventory_level"]["available"] == 10

    order_resp = client.create_order({"order": {"line_items": []}})
    assert order_resp["order"]["id"] == 98765


def test_woocommerce_client_real_http_calls(monkeypatch):
    """Verify WooCommerceClient real HTTP dispatch with mock transport."""
    monkeypatch.setattr(settings, "USE_MOCKS", False)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "products/401/variations" in url:
            return httpx.Response(200, json=[{"id": 4011, "name": "Size 6", "stock_quantity": 4}])
        if "products" in url and "orders" not in url:
            return httpx.Response(200, json=[{"id": 401, "name": "WC Necklace", "type": "variable"}])
        if "orders" in url:
            return httpx.Response(200, json={"id": 8888, "status": "processing", "total": "2500.00"})
        return httpx.Response(404)

    mock_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = WooCommerceClient(
        store_url="https://mystore.example.com",
        consumer_key="ck_test_123",
        consumer_secret="cs_test_456",
        http_client=mock_client,
    )

    assert client.base_url == "https://mystore.example.com/wp-json/wc/v3/"
    products = client.get_products()
    assert len(products) == 1
    assert products[0]["id"] == 401

    variations = client.get_variations(401)
    assert len(variations) == 1
    assert variations[0]["id"] == 4011

    order_resp = client.create_order({"line_items": []})
    assert order_resp["id"] == 8888


def test_shopify_provider_edge_cases_and_alerts(deep_test_db):
    """Verify edge cases in ShopifyInventoryService: reservations, adjustments, and alerts."""
    service = ShopifyInventoryService(tenant_id="tenant-deep-test", session_factory=deep_test_db)

    # 1. Product not found stock query
    assert service.get_stock("non-existent-product") is None

    # 2. Seed product with variant
    with deep_test_db() as db:
        prod = ProductORM(
            id="shopify-101",
            name="Emerald Studs",
            price=2200.0,
            category="Earrings",
            material="Gold",
            description="Green emerald earrings",
            is_active=True,
            created_at=utcnow(),
        )
        variant = ProductVariantORM(
            id="shopify-var-101-g",
            product_id="shopify-101",
            external_variant_id="99001",
            title="Gold",
            price=2200.0,
            color="Gold",
            quantity=2,
            low_stock_threshold=2,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        inv = InventoryItemORM(
            product_id="shopify-101",
            quantity=2,
            low_stock_threshold=2,
            posted_on_instagram=True,
            updated_at=utcnow(),
        )
        db.add_all([prod, variant, inv])
        db.commit()

    # Query with specific variant & color
    stock = service.get_stock("shopify-101", color="Gold")
    assert stock is not None
    assert stock.quantity == 2
    assert stock.low_stock is True

    # Unknown variant returns None
    assert service.get_stock("shopify-101", variant_id="unknown-var") is None

    # Reserve more than available -> fails
    assert service.reserve("shopify-101", 5, variant_id="shopify-var-101-g") is False

    # Reserve successfully -> generates low_stock or out_of_stock alert
    assert service.reserve("shopify-101", 2, variant_id="shopify-var-101-g") is True
    updated_stock = service.get_stock("shopify-101", variant_id="shopify-var-101-g")
    assert updated_stock.quantity == 0

    alerts = service.get_alerts()
    assert any(a.product_id == "shopify-101" for a in alerts)

    # Adjust stock: negative resulting in negative rejected
    ok, st, prev, err = service.adjust_stock("shopify-101", -5, variant_id="shopify-var-101-g")
    assert ok is False
    assert "resulting quantity would be negative" in (err or "")

    # Adjust stock: positive adjustment restores stock
    ok, st, prev, err = service.adjust_stock("shopify-101", 10, variant_id="shopify-var-101-g")
    assert ok is True
    assert st.quantity == 10

    # Test get_all_products_with_stock
    all_prods = service.get_all_products_with_stock()
    assert len(all_prods) >= 1
    assert any(p["product_id"] == "shopify-101" for p in all_prods)

    # Test remove_product_from_shopify
    service.remove_product_from_shopify({"id": 101})
    with deep_test_db() as db:
        p = db.query(ProductORM).filter_by(id="shopify-101").first()
        assert p.is_active is False


def test_woocommerce_provider_edge_cases_and_alerts(deep_test_db):
    """Verify edge cases in WooCommerceInventoryService: reservations, adjustments, and alerts."""
    service = WooCommerceInventoryService(tenant_id="tenant-deep-test", session_factory=deep_test_db)

    # 1. Product not found
    assert service.get_stock("non-existent-wc") is None

    # 2. Seed product with variant
    with deep_test_db() as db:
        prod = ProductORM(
            id="wc-201",
            name="Silk Scarf",
            price=1500.0,
            category="Accessories",
            material="Silk",
            description="Pure silk scarf",
            is_active=True,
            created_at=utcnow(),
        )
        variant = ProductVariantORM(
            id="wc-var-201-red",
            product_id="wc-201",
            external_variant_id="88001",
            title="Red",
            price=1500.0,
            color="Red",
            quantity=3,
            low_stock_threshold=2,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        inv = InventoryItemORM(
            product_id="wc-201",
            quantity=3,
            low_stock_threshold=2,
            posted_on_instagram=True,
            updated_at=utcnow(),
        )
        db.add_all([prod, variant, inv])
        db.commit()

    # Specific color lookup
    stock = service.get_stock("wc-201", color="Red")
    assert stock is not None
    assert stock.quantity == 3

    # Unknown color lookup returns None
    assert service.get_stock("wc-201", color="Blue") is None

    # Oversell reservation fails
    assert service.reserve("wc-201", 10, variant_id="wc-var-201-red") is False

    # Successful reservation
    assert service.reserve("wc-201", 2, variant_id="wc-var-201-red") is True
    assert service.get_stock("wc-201", variant_id="wc-var-201-red").quantity == 1

    # Adjust stock: invalid negative
    ok, st, prev, err = service.adjust_stock("wc-201", -5, variant_id="wc-var-201-red")
    assert ok is False

    # Adjust stock: positive
    ok, st, prev, err = service.adjust_stock("wc-201", 5, variant_id="wc-var-201-red")
    assert ok is True
    assert st.quantity == 6

    # get_all_products_with_stock
    all_prods = service.get_all_products_with_stock()
    assert any(p["product_id"] == "wc-201" for p in all_prods)

    # remove_product_from_woocommerce
    service.remove_product_from_woocommerce({"id": 201})
    with deep_test_db() as db:
        p = db.query(ProductORM).filter_by(id="wc-201").first()
        assert p.is_active is False

    # sync_product_from_woocommerce (create and update)
    wc_payload = {
        "id": 202,
        "name": "Amber Pendant",
        "price": "3400.00",
        "description": "Baltic amber pendant",
        "status": "publish",
        "attributes": [
            {"name": "Color", "options": ["Honey", "Cherry"]},
            {"name": "Size", "options": ["Small", "Large"]},
        ],
        "images": [{"src": "https://example.com/amber.jpg"}],
    }
    p_synced = service.sync_product_from_woocommerce(wc_payload)
    assert p_synced.id == "wc-202"
    assert p_synced.price == 3400.0
    assert "Honey" in p_synced.colors

    # Update existing
    wc_payload["price"] = "3200.00"
    p_updated = service.sync_product_from_woocommerce(wc_payload)
    assert p_updated.price == 3200.0

    # find_products keyword search
    found = service.find_products("amber")
    assert len(found) >= 1
    assert found[0].id == "wc-202"


def test_inventory_factory_provider_resolution(deep_test_db):
    """Test factory resolution for different tenant configurations."""
    # 1. Non-existent tenant defaults to SQLite
    s1 = get_inventory_service_for_tenant("non-existent-tenant")
    assert isinstance(s1, SQLiteInventoryService)

    # 2. Tenant with shopify provider
    s2 = get_inventory_service_for_tenant("tenant-deep-test")
    assert isinstance(s2, ShopifyInventoryService)

    # 3. Tenant configured with woocommerce
    with deep_test_db() as db:
        wc_tenant = TenantORM(
            id="tenant-wc-test",
            name="WooCommerce Shop",
            slug="wc-shop",
            encrypted_settings=encrypt_tenant_settings({
                "inventory_provider": "woocommerce",
                "woocommerce_url": "https://wc.example.com",
                "woocommerce_consumer_key": "ck_123",
                "woocommerce_consumer_secret": "cs_456",
            }),
        )
        db.add(wc_tenant)
        db.commit()

    s3 = get_inventory_service_for_tenant("tenant-wc-test")
    assert isinstance(s3, WooCommerceInventoryService)

    # 4. Tenant with corrupted encrypted settings falls back safely to SQLite
    with deep_test_db() as db:
        corrupted = TenantORM(
            id="tenant-corrupted",
            name="Corrupted Shop",
            slug="corrupted-shop",
            encrypted_settings="not-valid-fernet-token",
        )
        db.add(corrupted)
        db.commit()

    s4 = get_inventory_service_for_tenant("tenant-corrupted")
    assert isinstance(s4, SQLiteInventoryService)


def test_shopify_routes_status_reconcile_and_disconnect(deep_test_db):
    """Test Shopify integration management endpoints."""
    client = TestClient(app)
    headers = {
        "Authorization": "Bearer deep_test_key",
        "X-Tenant-Id": "tenant-deep-test",
    }

    # Status
    res_status = client.get("/integrations/shopify/status", headers=headers)
    assert res_status.status_code == 200
    assert res_status.json()["connected"] is True
    assert res_status.json()["inventory_provider"] == "shopify"

    # Reconcile
    res_rec = client.post("/integrations/shopify/reconcile", headers=headers)
    assert res_rec.status_code == 200
    assert res_rec.json()["reconciled"] is True

    # Disconnect
    res_disc = client.post("/integrations/shopify/disconnect", headers=headers)
    assert res_disc.status_code == 200
    assert res_disc.json()["status"] == "disconnected"
    assert res_disc.json()["inventory_provider"] == "sqlite"

    # Status after disconnect
    res_status2 = client.get("/integrations/shopify/status", headers=headers)
    assert res_status2.json()["connected"] is False
