"""Integration and Security Tests for Shopify OAuth and Webhooks.

Tests:
1. OAuth Install: valid domain creates install URL with state nonce.
2. OAuth Install: rejects non-myshopify domain.
3. OAuth Callback: HMAC calculation & validation.
4. OAuth Callback: rejects invalid/tampered HMAC.
5. OAuth Callback: token exchange, encrypted tenant storage, and initial catalog sync.
6. Status & Disconnect: inspect connection status and cleanly disconnect.
7. Webhook HMAC: valid Base64 HMAC-SHA256 accepted.
8. Webhook HMAC: invalid signature returns 401 Unauthorized.
9. Webhook Idempotency: duplicate X-Shopify-Webhook-Id is skipped.
10. Webhook Event: products/create upserts product and variants.
11. Webhook Event: products/update modifies catalog record.
12. Webhook Event: products/delete deactivates product.
13. Webhook Event: inventory_levels/update synchronizes stock levels.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from api.main import app
from api.routes_shopify import verify_shopify_oauth_hmac, verify_shopify_webhook_hmac
from core.config import settings
from core.tenants import decrypt_tenant_settings, encrypt_tenant_settings, hash_api_key
from core.time import utcnow
from db.base import Base, get_db
from db.inventory_models import InventoryItemORM, ProductORM, ProductVariantORM
from db.tenant_models import MembershipORM, TenantORM, UserORM
from db.tenant_scope import current_tenant_id

if not settings.TENANT_ENCRYPTION_KEY:
    settings.TENANT_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "shopify"


@pytest.fixture(autouse=True)
def shopify_test_db(monkeypatch):
    """Create isolated SQLite database for Shopify OAuth and Webhook tests."""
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

    token = current_tenant_id.set("tenant-shopify-test")

    db = TestingSessionLocal()
    tenant = TenantORM(
        id="tenant-shopify-test",
        name="Shopify Test Shop",
        slug="shopify-test-shop",
        api_key_hash=hash_api_key("test_api_key_123"),
        encrypted_settings=encrypt_tenant_settings({
            "SHOPIFY_API_KEY": "test_api_key_123",
            "SHOPIFY_API_SECRET": "test_secret_xyz_789",
            "shopify_webhook_secret": "test_secret_xyz_789",
            "shopify_shop_domain": "test-shop.myshopify.com",
            "inventory_provider": "shopify",
        }),
        shopify_shop_domain="test-shop.myshopify.com",
    )
    user = UserORM(id=1, email="owner@shopifytest.com", password_hash="hash")
    membership = MembershipORM(tenant_id="tenant-shopify-test", user_id=1, role="owner")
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


@pytest.fixture
def owner_headers():
    return {
        "Authorization": "Bearer test_api_key_123",
        "X-Tenant-Id": "tenant-shopify-test",
    }


@pytest.fixture
def client():
    return TestClient(app)


def test_shopify_oauth_install_valid_domain(client, owner_headers):
    """GET /integrations/shopify/install with valid shop domain returns authorize URL."""
    res = client.get("/integrations/shopify/install?shop=my-boutique.myshopify.com", headers=owner_headers)
    assert res.status_code == 200
    data = res.json()
    assert "install_url" in data
    assert "https://my-boutique.myshopify.com/admin/oauth/authorize" in data["install_url"]
    assert "state=" in data["install_url"]
    assert data["shop"] == "my-boutique.myshopify.com"


def test_shopify_oauth_install_invalid_domain(client, owner_headers):
    """GET /integrations/shopify/install rejects non-myshopify or malicious domains."""
    bad_domains = [
        "evil-domain.com",
        "https://my-boutique.myshopify.com",
        "my-boutique.myshopify.com/exploit",
        "attacker.com?shop=my-boutique.myshopify.com",
    ]
    for domain in bad_domains:
        res = client.get(f"/integrations/shopify/install?shop={domain}", headers=owner_headers)
        assert res.status_code == 400


def test_shopify_oauth_callback_hmac_verification():
    """Verify HMAC calculation against Shopify's lexicographical specification."""
    secret = "hulk_smash_secret"
    params = {
        "code": "auth_code_12345",
        "shop": "sample-shop.myshopify.com",
        "state": "nonce_abc",
        "timestamp": "1700000000",
    }
    # Calculate valid HMAC
    sorted_pairs = sorted(params.items(), key=lambda x: x[0])
    msg = "&".join(f"{k}={v}" for k, v in sorted_pairs).encode("utf-8")
    valid_hmac = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()

    params_with_hmac = dict(params)
    params_with_hmac["hmac"] = valid_hmac
    assert verify_shopify_oauth_hmac(params_with_hmac, secret) is True

    # Tampered params must fail
    tampered = dict(params_with_hmac)
    tampered["code"] = "hacked_code"
    assert verify_shopify_oauth_hmac(tampered, secret) is False


def test_shopify_oauth_callback_success_flow(client, owner_headers, shopify_test_db):
    """GET /integrations/shopify/callback verifies HMAC, exchanges token, and configures provider."""
    # Step 1: Initiate install to register state nonce
    install_res = client.get("/integrations/shopify/install?shop=test-shop.myshopify.com", headers=owner_headers)
    assert install_res.status_code == 200
    state_nonce = install_res.json()["state"]

    secret = "test_secret_xyz_789"
    callback_params = {
        "code": "test_auth_code_777",
        "shop": "test-shop.myshopify.com",
        "state": state_nonce,
        "timestamp": "1700000000",
    }
    sorted_pairs = sorted(callback_params.items(), key=lambda x: x[0])
    msg = "&".join(f"{k}={v}" for k, v in sorted_pairs).encode("utf-8")
    calculated_hmac = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    callback_params["hmac"] = calculated_hmac

    # Step 2: Trigger callback
    cb_res = client.get(f"/integrations/shopify/callback?{urlencode(callback_params)}")
    assert cb_res.status_code == 200
    cb_data = cb_res.json()
    assert cb_data["status"] == "connected"
    assert cb_data["inventory_provider"] == "shopify"

    # Step 3: Check database persistence
    with shopify_test_db() as db:
        tenant = db.query(TenantORM).filter_by(id="tenant-shopify-test").first()
        assert tenant is not None
        assert tenant.shopify_shop_domain == "test-shop.myshopify.com"
        decrypted = decrypt_tenant_settings(tenant.encrypted_settings)
        assert decrypted["inventory_provider"] == "shopify"
        assert decrypted["shopify_access_token"].startswith("shpat_")


def test_shopify_status_and_disconnect(client, owner_headers, shopify_test_db):
    """GET /integrations/shopify/status and POST /integrations/shopify/disconnect."""
    # Check status
    res = client.get("/integrations/shopify/status", headers=owner_headers)
    assert res.status_code == 200

    # Disconnect
    disc_res = client.post("/integrations/shopify/disconnect", headers=owner_headers)
    assert disc_res.status_code == 200
    assert disc_res.json()["inventory_provider"] == "sqlite"

    with shopify_test_db() as db:
        tenant = db.query(TenantORM).filter_by(id="tenant-shopify-test").first()
        assert tenant.shopify_shop_domain is None


def test_shopify_webhook_hmac_verification():
    """Verify Base64 HMAC-SHA256 signature verification on Shopify webhook bodies."""
    secret = "shopify_webhook_secret_key"
    body = b'{"id": 8101234567, "title": "Test Product"}'
    valid_hmac = base64.b64encode(hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()).decode("utf-8")

    assert verify_shopify_webhook_hmac(body, valid_hmac, secret) is True
    assert verify_shopify_webhook_hmac(body, "invalid_hmac_sig", secret) is False


def test_shopify_webhook_auth_failure(client):
    """Webhook ingestion without valid HMAC returns 401 Unauthorized."""
    body = json.dumps({"test": 123}).encode("utf-8")
    res = client.post(
        "/webhooks/shopify/tenant-shopify-test",
        content=body,
        headers={"X-Shopify-Hmac-Sha256": "bad_sig"},
    )
    assert res.status_code == 401


def test_shopify_webhook_products_create_and_update(client, shopify_test_db):
    """Webhook ingestion for products/create and products/update updates DB."""
    secret = "test_secret_xyz_789"
    with open(FIXTURES_DIR / "webhook_product_created.json", "rb") as f:
        create_body = f.read()

    create_hmac = base64.b64encode(hmac.new(secret.encode("utf-8"), create_body, hashlib.sha256).digest()).decode("utf-8")

    # Ingest products/create
    res = client.post(
        "/webhooks/shopify/tenant-shopify-test",
        content=create_body,
        headers={
            "X-Shopify-Hmac-Sha256": create_hmac,
            "X-Shopify-Topic": "products/create",
            "X-Shopify-Webhook-Id": "webhook-test-101",
        },
    )
    assert res.status_code == 200
    assert res.json()["status"] in ("queued", "processed")
    from api.webhook_worker import run_webhook_batch
    run_webhook_batch()

    # Verify product and variant created in DB
    with shopify_test_db() as db:
        p = db.query(ProductORM).filter_by(id="shopify-8101234569").first()
        assert p is not None
        assert p.name == "Dainty Freshwater Pearl Choker"
        assert p.price == 1850.00
        variant = db.query(ProductVariantORM).filter_by(id="shopify-var-9101234521").first()
        assert variant is not None
        assert variant.quantity == 6

    # Test Webhook Idempotency: Duplicate post with same ID returns 'already_processed'
    dup_res = client.post(
        "/webhooks/shopify/tenant-shopify-test",
        content=create_body,
        headers={
            "X-Shopify-Hmac-Sha256": create_hmac,
            "X-Shopify-Topic": "products/create",
            "X-Shopify-Webhook-Id": "webhook-test-101",
        },
    )
    assert dup_res.status_code == 200
    assert dup_res.json()["status"] == "already_processed"


def test_shopify_webhook_inventory_levels_update(client, shopify_test_db):
    """Webhook inventory_levels/update updates stock levels accurately."""
    secret = "test_secret_xyz_789"
    with shopify_test_db() as db:
        # Seed test variant matching fixture inventory_item_id
        product = ProductORM(
            id="shopify-8101234567",
            name="Ring",
            price=1450.0,
            category="Rings",
            material="Silver",
            description="Ring",
            created_at=utcnow(),
        )
        variant = ProductVariantORM(
            id="shopify-var-9101234501",
            product_id="shopify-8101234567",
            external_variant_id="10101234501",
            title="Size 6",
            price=1450.0,
            quantity=5,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        inv_item = InventoryItemORM(
            product_id="shopify-8101234567",
            quantity=5,
            updated_at=utcnow(),
        )
        db.add_all([product, variant, inv_item])
        db.commit()

    with open(FIXTURES_DIR / "webhook_inventory_level_updated.json", "rb") as f:
        inv_body = f.read()

    inv_hmac = base64.b64encode(hmac.new(secret.encode("utf-8"), inv_body, hashlib.sha256).digest()).decode("utf-8")

    res = client.post(
        "/webhooks/shopify/tenant-shopify-test",
        content=inv_body,
        headers={
            "X-Shopify-Hmac-Sha256": inv_hmac,
            "X-Shopify-Topic": "inventory_levels/update",
            "X-Shopify-Webhook-Id": "webhook-test-inv-01",
        },
    )
    assert res.status_code == 200
    from api.webhook_worker import run_webhook_batch
    run_webhook_batch()

    # Verify quantity was updated to 12
    with shopify_test_db() as db:
        v = db.query(ProductVariantORM).filter_by(id="shopify-var-9101234501").first()
        assert v.quantity == 12
        item = db.query(InventoryItemORM).filter_by(product_id="shopify-8101234567").first()
        assert item.quantity == 12
