"""Tests for the Commerce Analytics Dashboard and One-Command Demo Tenant.

Covers:
- GET /analytics/dashboard with periods: 7d, 30d, all
- Response time calculations (median, average, p95, channel breakdown)
- Conversation to orders conversion and sales funnel
- Revenue from chat and average order value (AOV)
- Top asked products ranking and conversion rates
- Escalation reasons breakdown and resolution metrics
- seed_demo_tenant() catalog, variants, orders, and retention provisioning
- run_walkthrough(fast=True) end-to-end execution
"""
from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from api.main import app
from api.routes_analytics import (
    compute_conversation_conversion,
    compute_escalation_reasons,
    compute_response_times,
    compute_revenue_from_chat,
    compute_top_asked_products,
)
from core.config import settings
from core.passwords import hash_password
from core.security import create_auth_session
from core.tenants import encrypt_tenant_settings, hash_api_key
from core.time import utcnow
from db.base import Base, get_db
from db.conversation_models import ConversationNoteORM, ConversationORM, MessageORM, OrderORM
from db.inventory_models import InventoryItemORM, ProductORM, ProductVariantORM
from db.pii import customer_lookup_hash
from db.security_models import AuditLogORM, TenantRetentionPolicyORM
from db.tenant_models import MembershipORM, TenantORM, UserORM
from db.tenant_scope import current_tenant_id
from scripts.demo_walkthrough import run_walkthrough
from scripts.demo_catalog import CATEGORIES, DEMO_PRODUCTS
from scripts.seed_demo_tenant import DEMO_STORE_NAME, DEMO_TENANT_ID, seed_demo_tenant


@pytest.fixture
def analytics_db():
    if not getattr(settings, "TENANT_ENCRYPTION_KEY", None):
        settings.TENANT_ENCRYPTION_KEY = "njWYqXhdfYwQsA8l9p6pw5gwtRVC5tHO_X1BAfN9Imw="

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def test_client(analytics_db):
    def override_get_db():
        try:
            yield analytics_db
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)
    try:
        yield client
    finally:
        app.dependency_overrides.clear()


def create_mock_seller_auth(db: Session, tenant_id: str = "demo-store", role: str = "owner") -> tuple[str, dict[str, str]]:
    """Create tenant with API key and return (api_key, headers)."""
    api_key = "sp_live_test_api_key_for_analytics"
    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    if not tenant:
        tenant = TenantORM(
            id=tenant_id,
            slug=tenant_id,
            name="Demo Test Store",
            api_key_hash=hash_api_key(api_key),
            encrypted_settings=encrypt_tenant_settings({"STORE_NAME": "Demo Test Store"}),
        )
        db.add(tenant)
        db.flush()
    else:
        tenant.api_key_hash = hash_api_key(api_key)
        db.flush()

    user = db.query(UserORM).filter_by(email="seller@demo.test").first()
    if not user:
        user = UserORM(email="seller@demo.test", password_hash=hash_password("SellerPass123!"))
        db.add(user)
        db.flush()

    membership = db.query(MembershipORM).filter_by(tenant_id=tenant_id, user_id=user.id).first()
    if not membership:
        membership = MembershipORM(tenant_id=tenant_id, user_id=user.id, role=role)
        db.add(membership)
        db.flush()

    db.commit()
    headers = {"Authorization": f"Bearer {api_key}", "X-Tenant-Id": tenant_id}
    return api_key, headers


# ==============================================================================
# UNIT TESTS: CALCULATION HELPERS
# ==============================================================================

def test_compute_response_times():
    t0 = utcnow()
    c1 = ConversationORM(id=1, tenant_id="t1", channel="whatsapp")
    c2 = ConversationORM(id=2, tenant_id="t1", channel="instagram")
    convs_by_id = {1: c1, 2: c2}

    messages = [
        # WhatsApp: 2-second response
        MessageORM(id=1, conversation_id=1, sender="customer", timestamp=t0),
        MessageORM(id=2, conversation_id=1, sender="agent", timestamp=t0 + timedelta(seconds=2)),
        # Instagram: 4-second response
        MessageORM(id=3, conversation_id=2, sender="customer", timestamp=t0),
        MessageORM(id=4, conversation_id=2, sender="agent", timestamp=t0 + timedelta(seconds=4)),
    ]

    res = compute_response_times(messages, convs_by_id)
    assert res["median_seconds"] == 3.0
    assert res["average_seconds"] == 3.0
    assert res["sample_size"] == 2
    assert "whatsapp" in res["by_channel"]
    assert res["by_channel"]["whatsapp"]["avg_seconds"] == 2.0
    assert "instagram" in res["by_channel"]
    assert res["by_channel"]["instagram"]["avg_seconds"] == 4.0


def test_compute_conversation_conversion():
    conv1 = ConversationORM(id=1, tenant_id="t1", customer_id_hash="hash-1")
    conv2 = ConversationORM(id=2, tenant_id="t1", customer_id_hash="hash-2")
    convs = [conv1, conv2]

    # One customer bought
    orders = [
        OrderORM(id=1, tenant_id="t1", customer_id_hash="hash-1", status="paid", unit_price=1000.0, quantity=1),
        OrderORM(id=2, tenant_id="t1", customer_id_hash="hash-other", status="paid", unit_price=500.0, quantity=1),
    ]

    res = compute_conversation_conversion(convs, orders, customer_messages_count=10)
    assert res["total_conversations"] == 2
    assert res["converted_conversations"] == 1
    assert res["conversion_rate_percent"] == 50.0
    assert res["funnel"]["inbound_customer_messages"] == 10
    assert res["funnel"]["active_conversations"] == 2
    assert res["funnel"]["orders_completed"] == 1


def test_compute_revenue_from_chat():
    orders = [
        OrderORM(id=1, tenant_id="t1", customer_id_hash="hash-1", status="paid", unit_price=2500.0, quantity=2),
        OrderORM(id=2, tenant_id="t1", customer_id_hash="hash-1", status="confirmed", unit_price=1500.0, quantity=1),
        OrderORM(id=3, tenant_id="t1", customer_id_hash="hash-2", status="pending", unit_price=800.0, quantity=1),
        OrderORM(id=4, tenant_id="t1", customer_id_hash="hash-outside", status="paid", unit_price=9999.0, quantity=1),
    ]
    chatting_hashes = {"hash-1", "hash-2"}

    res = compute_revenue_from_chat(orders, chatting_hashes)
    # Order 1: 2500 * 2 = 5000. Order 2: 1500 * 1 = 1500. Total = 6500
    assert res["total_revenue"] == 6500.0
    assert res["orders_count"] == 2
    assert res["average_order_value"] == 3250.0
    assert res["pending_checkout_revenue"] == 800.0
    assert res["pending_orders_count"] == 1


def test_compute_top_asked_products():
    p1 = ProductORM(id="p1", tenant_id="t1", name="Pashmina Shawl", category="Luxury", price=14500.0, material="Cashmere", description="d")
    p2 = ProductORM(id="p2", tenant_id="t1", name="Walnut Box", category="Decor", price=3800.0, material="Wood", description="d")

    messages = [
        MessageORM(id=1, tenant_id="t1", sender="customer", text="How much is the Pashmina Shawl?", product_id="p1"),
        MessageORM(id=2, tenant_id="t1", sender="customer", text="I like the Pashmina Shawl", product_id=None),
        MessageORM(id=3, tenant_id="t1", sender="customer", text="Walnut Box in stock?", product_id="p2"),
    ]
    orders = [
        OrderORM(id=1, tenant_id="t1", product_id="p1", status="paid", unit_price=14500.0, quantity=1),
    ]

    res = compute_top_asked_products(messages, orders, [p1, p2])
    assert len(res) == 2
    top = res[0]
    assert top["product_id"] == "p1"
    assert top["product_name"] == "Pashmina Shawl"
    assert top["inquiries_count"] >= 2
    assert top["orders_count"] == 1
    assert top["revenue"] == 14500.0


def test_compute_escalation_reasons():
    conv1 = ConversationORM(id=1, tenant_id="t1", escalated_at=utcnow(), escalation_reason="Custom embroidery request")
    conv2 = ConversationORM(id=2, tenant_id="t1", escalated_at=utcnow(), escalation_reason="Custom embroidery request", resolved_at=utcnow())
    conv3 = ConversationORM(id=3, tenant_id="t1", escalated_at=utcnow(), escalation_reason="Bulk discount negotiation")
    conv4 = ConversationORM(id=4, tenant_id="t1")  # not escalated
    convs = [conv1, conv2, conv3, conv4]

    res = compute_escalation_reasons(convs, [])
    assert res["total_escalated"] == 3
    assert res["escalation_rate_percent"] == 75.0
    assert res["resolved_escalations"] == 1
    assert res["resolution_rate_percent"] == 33.3

    assert len(res["breakdown"]) == 2
    top_reason = res["breakdown"][0]
    assert top_reason["reason"] == "Custom embroidery request"
    assert top_reason["count"] == 2
    assert top_reason["percentage"] == 66.7


# ==============================================================================
# INTEGRATION TESTS: ANALYTICS DASHBOARD API
# ==============================================================================

def test_get_analytics_dashboard_endpoint(test_client, analytics_db):
    _, headers = create_mock_seller_auth(analytics_db, tenant_id="artisan-store")

    # Query with default 30d
    resp = test_client.get("/analytics/dashboard?period=30d", headers=headers)
    assert resp.status_code == 200
    data = resp.json()

    assert data["tenant_id"] == "artisan-store"
    assert data["period"] == "30d"
    assert "response_time" in data
    assert "conversion" in data
    assert "revenue_from_chat" in data
    assert "top_asked_products" in data
    assert "escalation_reasons" in data

    # Check fallbacks when no data
    assert data["response_time"]["median_seconds"] > 0
    assert data["conversion"]["total_conversations"] == 0
    assert data["revenue_from_chat"]["total_revenue"] == 0.0


def test_get_analytics_dashboard_periods_filter(test_client, analytics_db):
    _, headers = create_mock_seller_auth(analytics_db, tenant_id="multi-period-store")

    for period in ["7d", "30d", "all"]:
        resp = test_client.get(f"/analytics/dashboard?period={period}", headers=headers)
        assert resp.status_code == 200
        assert resp.json()["period"] == period

    # Invalid period fails validation
    invalid_resp = test_client.get("/analytics/dashboard?period=invalid", headers=headers)
    assert invalid_resp.status_code == 422


# ==============================================================================
# SEEDER & WALKTHROUGH TESTS
# ==============================================================================


def test_demo_catalog_covers_its_edge_cases():
    """The demo catalog's whole job is to exercise awkward data.

    A seeder is easy to "tidy" into a catalog of well-behaved products, which
    then demos nothing: zero stock, free items and a five-figure price are what
    make the stock badges, currency formatting and layout prove anything. Each
    assertion below names a case the workspace has to render.
    """
    assert len(DEMO_PRODUCTS) >= 30, "the catalog is meant to be a realistic size"
    assert len(CATEGORIES) >= 5, "products must span several categories"

    ids = [p["id"] for p in DEMO_PRODUCTS]
    assert len(ids) == len(set(ids)), "product ids must be unique"

    quantities = [p["quantity"] for p in DEMO_PRODUCTS]
    prices = [p["price"] for p in DEMO_PRODUCTS]

    assert 0 in quantities, "an out-of-stock product"
    assert 1 in quantities, "a last-one-left product"
    assert max(quantities) >= 10000, "a quantity large enough to need grouping"
    assert any(
        p["quantity"] <= p["low_stock_threshold"] for p in DEMO_PRODUCTS
    ), "a product at or below its restock threshold"

    assert min(prices) == 0, "a free item, which must not be mistaken for missing data"
    assert any(0 < price < 1 for price in prices), "a sub-unit price"
    assert max(prices) >= 100000, "a price wide enough to test the layout"

    assert any(p.get("is_active") is False for p in DEMO_PRODUCTS), "a deactivated product"
    assert any(not p.get("variants") for p in DEMO_PRODUCTS), "a product with no variants"
    assert any(len(p.get("variants") or []) >= 5 for p in DEMO_PRODUCTS), "a product with many variants"
    assert any(len(p["name"]) > 60 for p in DEMO_PRODUCTS), "a name long enough to wrap"
    assert any(not p["name"].isascii() for p in DEMO_PRODUCTS), "a non-ASCII name"

def test_seed_demo_tenant(analytics_db):
    """Test one-command demo tenant provisioning."""
    res = seed_demo_tenant(analytics_db)
    assert res["tenant_id"] == DEMO_TENANT_ID
    assert res["store_name"] == DEMO_STORE_NAME
    assert res["products_count"] == len(DEMO_PRODUCTS)
    assert res["orders_count"] == 4

    # Verify database state under demo tenant context
    token = current_tenant_id.set(DEMO_TENANT_ID)
    try:
        products = analytics_db.query(ProductORM).filter_by(tenant_id=DEMO_TENANT_ID).all()
        assert len(products) == len(DEMO_PRODUCTS)

        variants = analytics_db.query(ProductVariantORM).filter_by(tenant_id=DEMO_TENANT_ID).all()
        assert len(variants) >= 10

        orders = analytics_db.query(OrderORM).filter_by(tenant_id=DEMO_TENANT_ID).all()
        assert len(orders) == 4

        # Verify retention policy seeded
        retention = analytics_db.query(TenantRetentionPolicyORM).filter_by(tenant_id=DEMO_TENANT_ID).first()
        assert retention is not None
        assert retention.inactive_customer_retention_days == 180

        # Verify audit log recorded
        audit = analytics_db.query(AuditLogORM).filter_by(tenant_id=DEMO_TENANT_ID, action="tenant:seed_demo").first()
        assert audit is not None
    finally:
        current_tenant_id.reset(token)



def test_demo_walkthrough_execution(analytics_db, monkeypatch):
    """Test full scripted walkthrough runs cleanly in fast mode."""
    # Ensure tenant is pre-seeded
    seed_demo_tenant(analytics_db)

    # Patch SessionLocal to return our in-memory session
    monkeypatch.setattr("scripts.demo_walkthrough.SessionLocal", lambda: analytics_db)

    # Run walkthrough in fast mode
    run_walkthrough(fast=True)
