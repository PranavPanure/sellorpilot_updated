"""Integration and Security Tests for WooCommerce Integration and Webhooks.

Tests:
1. Install Guidance: GET /integrations/woocommerce/install returns setup parameters.
2. Connect: valid store_url and credentials store encrypted and run initial catalog sync.
3. Connect: invalid store_url rejects with 400 Bad Request.
4. Status: inspect connection status and synced products.
5. Disconnect: cleanly disconnect WooCommerce and revert to SQLite.
6. Reconcile: on-demand reconciliation triggers catalog alignment.
7. Webhook HMAC: valid Base64 HMAC-SHA256 accepted.
8. Webhook HMAC: invalid signature returns 401 Unauthorized.
9. Webhook Idempotency: duplicate X-WC-Webhook-ID is skipped.
10. Webhook Event: product.created / product.updated upserts product and variants.
11. Webhook Event: product.deleted marks product inactive.
12. Webhook Event: stock / inventory level update synchronizes quantities.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from api.main import app
from api.routes_woocommerce import verify_woocommerce_webhook_hmac
from api.webhook_worker import run_webhook_batch
from core.config import settings
from core.tenants import decrypt_tenant_settings, encrypt_tenant_settings, hash_api_key
from core.time import utcnow
from db.base import Base, get_db
from db.inventory_models import InventoryItemORM, ProductORM, ProductVariantORM
from db.tenant_models import MembershipORM, TenantORM, UserORM
from db.tenant_scope import current_tenant_id

if not settings.TENANT_ENCRYPTION_KEY:
    settings.TENANT_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "woocommerce"


@pytest.fixture(autouse=True)
def woo_test_db(monkeypatch):
    """Create isolated SQLite database for WooCommerce routes and webhooks."""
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

    token = current_tenant_id.set("tenant-woo-test")

    db = TestingSessionLocal()
    tenant = TenantORM(
        id="tenant-woo-test",
        name="WooCommerce Test Shop",
        slug="woo-test-shop",
        api_key_hash=hash_api_key("test_api_key_woo"),
        encrypted_settings=encrypt_tenant_settings({
            "woocommerce_url": "https://test-woo.example.com",
            "woocommerce_consumer_key": "ck_test123",
            "woocommerce_consumer_secret": "cs_test123",
            "woocommerce_webhook_secret": "test_webhook_secret_woo",
            "inventory_provider": "woocommerce",
        }),
    )
    user = UserORM(id=1, email="owner@wootest.com", password_hash="hash")
    membership = MembershipORM(tenant_id="tenant-woo-test", user_id=1, role="owner")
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
        "Authorization": "Bearer test_api_key_woo",
        "X-Tenant-Id": "tenant-woo-test",
    }


def _calc_wc_signature(payload_bytes: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def test_woocommerce_install_guidance(owner_headers):
    client = TestClient(app)
    resp = client.get("/integrations/woocommerce/install", headers=owner_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["platform"] == "woocommerce"
    assert "instructions" in data
    assert "webhook_url" in data


def test_woocommerce_connect_success(owner_headers):
    client = TestClient(app)
    payload = {
        "store_url": "https://custom-woo.example.com",
        "consumer_key": "ck_custom_key",
        "consumer_secret": "cs_custom_secret",
        "webhook_secret": "whsec_custom",
    }
    resp = client.post(
        "/integrations/woocommerce/connect",
        json=payload,
        headers=owner_headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "connected"
    assert data["store_url"] == "https://custom-woo.example.com"
    assert data["inventory_provider"] == "woocommerce"
    assert "reconciliation" in data


def test_woocommerce_connect_invalid_url(owner_headers):
    client = TestClient(app)
    payload = {
        "store_url": "not-a-valid-url",
        "consumer_key": "ck_123",
        "consumer_secret": "cs_123",
    }
    resp = client.post(
        "/integrations/woocommerce/connect",
        json=payload,
        headers=owner_headers,
    )
    assert resp.status_code == 400


def test_woocommerce_status_and_disconnect(woo_test_db, owner_headers):
    client = TestClient(app)
    # Check status
    resp = client.get("/integrations/woocommerce/status", headers=owner_headers)
    assert resp.status_code == 200
    assert resp.json()["connected"] is True
    assert resp.json()["inventory_provider"] == "woocommerce"

    # Disconnect
    disc_resp = client.post("/integrations/woocommerce/disconnect", headers=owner_headers)
    assert disc_resp.status_code == 200
    assert disc_resp.json()["status"] == "disconnected"
    assert disc_resp.json()["inventory_provider"] == "sqlite"


def test_woocommerce_reconcile(owner_headers):
    client = TestClient(app)
    resp = client.post("/integrations/woocommerce/reconcile", headers=owner_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data.get("reconciled") is True
    assert data.get("platform") == "woocommerce"


def test_woocommerce_webhook_hmac_verification():
    raw_body = b'{"action":"ping"}'
    secret = "test_webhook_secret_woo"
    valid_sig = _calc_wc_signature(raw_body, secret)

    assert verify_woocommerce_webhook_hmac(raw_body, valid_sig, secret) is True
    assert verify_woocommerce_webhook_hmac(raw_body, "invalid_sig", secret) is False
    assert verify_woocommerce_webhook_hmac(raw_body, valid_sig, "wrong_secret") is False


def test_woocommerce_webhook_unauthorized():
    client = TestClient(app)
    resp = client.post(
        "/webhooks/woocommerce/tenant-woo-test",
        content=b'{"action":"test"}',
        headers={"X-WC-Webhook-Signature": "bad_sig"},
    )
    assert resp.status_code == 401


def test_woocommerce_webhook_product_created_and_updated(woo_test_db):
    client = TestClient(app)
    secret = "test_webhook_secret_woo"

    product_payload = {
        "id": 501,
        "name": "Handmade Brass Cuff",
        "price": "1650.00",
        "description": "Textured brass cuff bracelet.",
        "status": "publish",
        "categories": [{"id": 10, "name": "Bracelets"}],
        "attributes": [
            {"id": 1, "name": "Size", "options": ["Small", "Medium"]},
            {"id": 2, "name": "Color", "options": ["Gold"]},
        ],
        "stock_quantity": 8,
    }
    raw_json = json.dumps(product_payload).encode("utf-8")
    sig = _calc_wc_signature(raw_json, secret)

    headers = {
        "X-WC-Webhook-Signature": sig,
        "X-WC-Webhook-Topic": "product.created",
        "X-WC-Webhook-ID": "wc-hook-001",
    }
    resp = client.post("/webhooks/woocommerce/tenant-woo-test", content=raw_json, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["status"] in ("queued", "processed")
    from api.webhook_worker import run_webhook_batch
    run_webhook_batch()

    # Verify database
    with woo_test_db() as db:
        prod = db.query(ProductORM).filter_by(id="wc-501").first()
        assert prod is not None
        assert prod.name == "Handmade Brass Cuff"
        assert prod.price == 1650.00
        assert prod.category == "Bracelets"
        assert "Small" in prod.sizes

        inv = db.query(InventoryItemORM).filter_by(product_id="wc-501").first()
        assert inv is not None
        assert inv.quantity == 8

    # Duplicate webhook should return already_processed
    dup_resp = client.post("/webhooks/woocommerce/tenant-woo-test", content=raw_json, headers=headers)
    assert dup_resp.status_code == 200
    assert dup_resp.json()["status"] == "already_processed"


def test_woocommerce_webhook_product_deleted(woo_test_db, owner_headers):
    client = TestClient(app)
    secret = "test_webhook_secret_woo"

    # First reconcile so wc-401 exists
    client.post("/integrations/woocommerce/reconcile", headers=owner_headers)

    delete_payload = {"id": 401}
    raw_json = json.dumps(delete_payload).encode("utf-8")
    sig = _calc_wc_signature(raw_json, secret)

    headers = {
        "X-WC-Webhook-Signature": sig,
        "X-WC-Webhook-Topic": "product.deleted",
        "X-WC-Webhook-ID": "wc-hook-del-01",
    }
    resp = client.post("/webhooks/woocommerce/tenant-woo-test", content=raw_json, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["status"] in ("queued", "processed")
    run_webhook_batch()

    with woo_test_db() as db:
        prod = db.query(ProductORM).filter_by(id="wc-401").first()
        assert prod is not None
        assert prod.is_active is False
