"""Behavioral unit and integration coverage for orders, worker, scheduler, meta, and payments."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

from agents.inventory.service import SQLiteInventoryService
import api.agent_scheduler as sched_mod
from api.agent_scheduler import (
    _normalize_sku,
    _run_tenant_sweep,
    _sweep_and_dispatch_inventory,
    agent_scheduler,
    sync_instagram_media,
)
import api.meta_worker as meta_worker_mod
from api.meta_worker import _claim_one, _process_meta_message, outbox_worker, run_outbox_batch
import api.routes_meta as meta_routes_mod
from api.routes_meta import (
    _apply_delivery_statuses,
    meta_integration_status,
    receive_meta_webhook,
    sync_instagram_catalog,
    verify_meta_webhook,
)
import api.routes_orders as orders_mod
from api.routes_orders import (
    FulfillmentPayload,
    PaymentVerificationPayload,
    PlaceOrderPayload,
    create_fulfillment,
    create_order,
    expire_unpaid_orders,
    list_orders,
    order_expiry_scheduler,
    place_dm_order_record,
    place_order_record,
    razorpay_webhook,
    restore_unpaid_order_stock,
    retry_order_label,
    schedule_shipment_pickup,
    track_shipment,
    verify_payment,
)
import api.worker as worker_mod
from core.config import settings
from core.meta import MetaProviderError
from core.payments import PaymentProviderError, RazorpayGateway
from core.schemas import AgentAction, Event, IncomingMessage, Intent
from core.shipping import ShippingProviderError
from core.time import utcnow
from db.agent_models import WebhookOutboxORM
from db.base import Base
from db.conversation_models import ConversationORM, MessageORM, OrderORM
from db.inventory_models import InventoryAlertORM, InventoryAuditORM, InventoryItemORM, ProductORM
from db.security_models import RazorpayEventORM
from db.tenant_models import TenantORM
from db.tenant_scope import current_tenant_id


@pytest.fixture
def memory_db(monkeypatch):
    """In-memory SQLite database wired for tenant 'default'."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    
    monkeypatch.setattr("db.base.SessionLocal", session_factory)
    monkeypatch.setattr("api.routes_orders.SessionLocal", session_factory)
    monkeypatch.setattr("api.agent_scheduler.SessionLocal", session_factory)
    monkeypatch.setattr("api.meta_worker.SessionLocal", session_factory)

    token = current_tenant_id.set("default")
    with session_factory() as db:
        tenant = TenantORM(
            id="default",
            name="Default Store",
            slug="default-store",
            encrypted_settings="",
            meta_page_id="page-123",
            meta_phone_number_id="phone-123",
        )
        db.add(tenant)
        prod = ProductORM(
            id="prod-101",
            tenant_id="default",
            name="Linen Shirt",
            price=1500.0,
            category="Apparel",
            material="Linen",
            description="Classic breathable linen shirt.",
            is_active=True,
        )
        db.add(prod)
        item = InventoryItemORM(
            tenant_id="default",
            product_id="prod-101",
            quantity=10,
            low_stock_threshold=3,
            posted_on_instagram=False,
        )
        db.add(item)
        db.commit()

    yield session_factory, engine
    current_tenant_id.reset(token)
    Base.metadata.drop_all(engine)
    engine.dispose()


# ==============================================================================
# 1. CORE PAYMENTS (core/payments.py)
# ==============================================================================

def test_razorpay_gateway_configured_property(monkeypatch):
    gw = RazorpayGateway()
    monkeypatch.setattr("core.payments.tenant_setting", lambda key: "key" if key == "RAZORPAY_KEY_ID" else None)
    assert not gw.configured
    monkeypatch.setattr("core.payments.tenant_setting", lambda key: "secret" if key == "RAZORPAY_KEY_SECRET" else None)
    assert not gw.configured
    monkeypatch.setattr("core.payments.tenant_setting", lambda key: "present")
    assert gw.configured


def test_razorpay_gateway_create_order(monkeypatch):
    gw = RazorpayGateway()
    monkeypatch.setattr("core.payments.tenant_setting", lambda key: None)
    with pytest.raises(PaymentProviderError, match="Razorpay keys are not configured"):
        gw.create_order(internal_order_id="SP-1", amount_paise=1000)

    monkeypatch.setattr("core.payments.tenant_setting", lambda key: "mock_key")

    # Success
    def mock_post_ok(url, auth, json, timeout):
        return MagicMock(raise_for_status=lambda: None, json=lambda: {"id": "order_123", "amount": 1000})
    monkeypatch.setattr("httpx.post", mock_post_ok)
    res = gw.create_order(internal_order_id="SP-1", amount_paise=1000)
    assert res["id"] == "order_123"

    # Mismatched amount
    def mock_post_bad_amt(url, auth, json, timeout):
        return MagicMock(raise_for_status=lambda: None, json=lambda: {"id": "order_123", "amount": 999})
    monkeypatch.setattr("httpx.post", mock_post_bad_amt)
    with pytest.raises(PaymentProviderError, match="invalid order response"):
        gw.create_order(internal_order_id="SP-1", amount_paise=1000)

    # HTTP error
    def mock_post_err(url, auth, json, timeout):
        req = httpx.Request("POST", url)
        raise httpx.HTTPStatusError("500", request=req, response=httpx.Response(500, request=req))
    monkeypatch.setattr("httpx.post", mock_post_err)
    with pytest.raises(PaymentProviderError, match="could not create the payment order"):
        gw.create_order(internal_order_id="SP-1", amount_paise=1000)


def test_razorpay_gateway_fetch_payment(monkeypatch):
    gw = RazorpayGateway()
    monkeypatch.setattr("core.payments.tenant_setting", lambda key: None)
    with pytest.raises(PaymentProviderError):
        gw.fetch_payment("pay_123")

    monkeypatch.setattr("core.payments.tenant_setting", lambda key: "key")
    monkeypatch.setattr("httpx.get", lambda url, auth, timeout: MagicMock(
        raise_for_status=lambda: None, json=lambda: {"id": "pay_123", "status": "captured"}))
    assert gw.fetch_payment("pay_123")["status"] == "captured"

    def mock_get_err(*args, **kwargs):
        raise httpx.RequestError("Network error")
    monkeypatch.setattr("httpx.get", mock_get_err)
    with pytest.raises(PaymentProviderError, match="could not be verified"):
        gw.fetch_payment("pay_123")


def test_razorpay_gateway_create_payment_link(monkeypatch):
    gw = RazorpayGateway()
    monkeypatch.setattr("core.payments.tenant_setting", lambda key: None)
    with pytest.raises(PaymentProviderError):
        gw.create_payment_link(internal_order_id="SP-1", amount_paise=2000, description="Test")

    monkeypatch.setattr("core.payments.tenant_setting", lambda key: "key")
    monkeypatch.setattr("httpx.post", lambda url, auth, json, timeout: MagicMock(
        raise_for_status=lambda: None, json=lambda: {"id": "link_123", "short_url": "https://rzp.io/l/123", "amount": 2000}))
    res = gw.create_payment_link(internal_order_id="SP-1", amount_paise=2000, description="Test", customer_name="Alice")
    assert res["id"] == "link_123"

    # Invalid payload response
    monkeypatch.setattr("httpx.post", lambda url, auth, json, timeout: MagicMock(
        raise_for_status=lambda: None, json=lambda: {"id": "link_123"}))
    with pytest.raises(PaymentProviderError, match="invalid payment link"):
        gw.create_payment_link(internal_order_id="SP-1", amount_paise=2000, description="Test")


def test_razorpay_gateway_signatures(monkeypatch):
    gw = RazorpayGateway()
    monkeypatch.setattr("core.payments.tenant_setting", lambda key: None)
    assert not gw.verify_checkout_signature("order_1", "pay_1", "sig")
    assert not gw.verify_webhook_signature(b"{}", "sig")

    secret = "rzp_secret_123"
    monkeypatch.setattr("core.payments.tenant_setting", lambda key: secret)

    # Checkout signature
    body = "order_1|pay_1".encode()
    valid_checkout = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    assert gw.verify_checkout_signature("order_1", "pay_1", valid_checkout)
    assert not gw.verify_checkout_signature("order_1", "pay_1", "wrong_sig")

    # Webhook signature
    payload = b'{"event":"payment.captured"}'
    valid_webhook = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    assert gw.verify_webhook_signature(payload, valid_webhook)
    assert not gw.verify_webhook_signature(payload, "invalid_sig")


# ==============================================================================
# 2. ORDERS & RAZORPAY WEBHOOK (api/routes_orders.py)
# ==============================================================================

def test_place_order_record_stock_failure_and_rollback(memory_db, monkeypatch):
    sessions, _ = memory_db
    inventory = SQLiteInventoryService(session_factory=sessions)
    with sessions() as db:
        # Non-existent product
        with pytest.raises(HTTPException) as exc:
            place_order_record(db, inventory, customer_id="web-123456789012345678901234567890123456",
                               product_id="non-existent", quantity=1, customer_name="Bob",
                               customer_phone="9876543210", shipping_address="Street 1", postal_code="560001")
        assert exc.value.status_code == 404

        # Oversell
        with pytest.raises(HTTPException) as exc:
            place_order_record(db, inventory, customer_id="web-123456789012345678901234567890123456",
                               product_id="prod-101", quantity=99, customer_name="Bob",
                               customer_phone="9876543210", shipping_address="Street 1", postal_code="560001")
        assert exc.value.status_code == 409

        # Simulate DB error after reserve
        monkeypatch.setattr(db, "commit", MagicMock(side_effect=RuntimeError("DB Commit failed")))
        with pytest.raises(RuntimeError):
            place_order_record(db, inventory, customer_id="web-123456789012345678901234567890123456",
                               product_id="prod-101", quantity=1, customer_name="Bob",
                               customer_phone="9876543210", shipping_address="Street 1", postal_code="560001")
        # Ensure stock compensation restored
        stock = inventory.get_stock("prod-101")
        assert stock.quantity == 10


def test_place_dm_order_record(memory_db, monkeypatch):
    sessions, _ = memory_db
    inventory = SQLiteInventoryService(session_factory=sessions)
    monkeypatch.setattr("core.payments.razorpay_gateway.create_payment_link",
                        lambda **kw: {"id": "link_999", "short_url": "https://rzp.io/l/999"})

    with sessions() as db:
        order = place_dm_order_record(db, inventory, customer_id="insta-123", product_id="prod-101",
                                     quantity=2, customer_phone="9988776655")
        assert order["status"] == "pending_payment"
        assert order["razorpay_payment_link_id"] == "link_999"
        assert order["payment_url"] == "https://rzp.io/l/999"
        assert inventory.get_stock("prod-101").quantity == 8

        # Payment link provider error rollbacks order and restores stock
        def mock_fail(**kw):
            raise PaymentProviderError("Link failed")
        monkeypatch.setattr("core.payments.razorpay_gateway.create_payment_link", mock_fail)
        with pytest.raises(PaymentProviderError):
            place_dm_order_record(db, inventory, customer_id="insta-123", product_id="prod-101",
                                  quantity=2, customer_phone="9988776655")
        assert inventory.get_stock("prod-101").quantity == 8


def test_expire_unpaid_orders_and_restore_stock(memory_db):
    sessions, _ = memory_db
    with sessions() as db:
        # Create an expired order
        old_time = utcnow() - timedelta(minutes=settings.ORDER_EXPIRY_MINUTES + 10)
        order = OrderORM(
            order_id="SP-EXPIRE-1", tenant_id="default", customer_id="web-cust1",
            product_id="prod-101", product_name="Linen Shirt", quantity=3, unit_price=1500, status="awaiting_payment",
            stock_restored=False, created_at=old_time
        )
        db.add(order)
        # Deduct stock to simulate reservation
        item = db.query(InventoryItemORM).filter_by(product_id="prod-101").one()
        item.quantity -= 3
        db.commit()

        count = expire_unpaid_orders(db)
        assert count == 1
        db.refresh(order)
        assert order.status == "cancelled"
        assert order.stock_restored is True
        db.refresh(item)
        assert item.quantity == 10

        # Running again does nothing (idempotent)
        assert expire_unpaid_orders(db) == 0


def test_create_order_production_and_gateway_failure(memory_db, monkeypatch):
    sessions, _ = memory_db
    inventory = SQLiteInventoryService(session_factory=sessions)
    req = MagicMock(spec=Request)
    req.client = SimpleNamespace(host="127.0.0.1")
    req.headers = {}

    payload = PlaceOrderPayload(
        product_id="prod-101", quantity=1, customer_id="web-123456789012345678901234567890123456",
        customer_name="Alice", customer_phone="9876543210", shipping_address="123 Street",
        postal_code="560001",
    )

    with sessions() as db:
        # Production check: online payments not configured raises 503
        monkeypatch.setattr("core.config.settings.APP_ENV", "production")
        monkeypatch.setattr("core.payments.RazorpayGateway.configured", property(lambda self: False))
        with pytest.raises(HTTPException) as exc:
            create_order(payload, req, db, inventory)
        assert exc.value.status_code == 503

        # Dev mode with gateway configured but create_order raises PaymentProviderError
        monkeypatch.setattr("core.config.settings.APP_ENV", "development")
        monkeypatch.setattr("core.payments.RazorpayGateway.configured", property(lambda self: True))
        monkeypatch.setattr("api.routes_orders.razorpay_gateway.create_order",
                            MagicMock(side_effect=PaymentProviderError("Gateway down")))
        with pytest.raises(HTTPException) as exc:
            create_order(payload, req, db, inventory)
        assert exc.value.status_code == 502
        # Ensure order is cleaned up
        assert db.query(OrderORM).filter_by(product_id="prod-101").count() == 0


def test_verify_payment_flow(memory_db, monkeypatch):
    sessions, _ = memory_db
    with sessions() as db:
        order = OrderORM(
            order_id="SP-VERIFY-1", tenant_id="default", customer_id="web-cust1",
            product_id="prod-101", product_name="Linen Shirt", quantity=1, unit_price=1500, status="pending_payment",
            razorpay_order_id="order_rzp_123", stock_restored=False, created_at=utcnow()
        )
        db.add(order)
        db.commit()

        payload = PaymentVerificationPayload(
            razorpay_order_id="order_rzp_123", razorpay_payment_id="pay_999", razorpay_signature="sig_ok"
        )

        # Mismatched razorpay_order_id
        bad_payload = PaymentVerificationPayload(
            razorpay_order_id="order_wrong", razorpay_payment_id="pay_999", razorpay_signature="sig_ok"
        )
        with pytest.raises(HTTPException) as exc:
            verify_payment("SP-VERIFY-1", bad_payload, db)
        assert exc.value.status_code == 404

        # Bad signature
        monkeypatch.setattr("api.routes_orders.razorpay_gateway.verify_checkout_signature", lambda o, p, s: False)
        with pytest.raises(HTTPException) as exc:
            verify_payment("SP-VERIFY-1", payload, db)
        assert exc.value.status_code == 400

        # Good signature, uncaptured status
        monkeypatch.setattr("api.routes_orders.razorpay_gateway.verify_checkout_signature", lambda o, p, s: True)
        monkeypatch.setattr("api.routes_orders.razorpay_gateway.fetch_payment",
                            lambda p: {"order_id": "order_rzp_123", "status": "authorized"})
        with pytest.raises(HTTPException) as exc:
            verify_payment("SP-VERIFY-1", payload, db)
        assert exc.value.status_code == 409

        # Captured status marks paid
        monkeypatch.setattr("api.routes_orders.razorpay_gateway.fetch_payment",
                            lambda p: {"order_id": "order_rzp_123", "status": "captured"})
        res = verify_payment("SP-VERIFY-1", payload, db)
        assert res["status"] == "paid"
        assert res["razorpay_payment_id"] == "pay_999"


@pytest.mark.asyncio
async def test_razorpay_webhook_signatures_and_events(memory_db, monkeypatch):
    sessions, _ = memory_db
    monkeypatch.setattr("api.routes_orders.razorpay_gateway.verify_webhook_signature", lambda b, s: s == "valid_sig")

    async def make_req(body: bytes):
        req = MagicMock(spec=Request)
        req.body = AsyncMock(return_value=body)
        return req

    with sessions() as db:
        # Invalid signature
        req = await make_req(b'{"event":"test"}')
        with pytest.raises(HTTPException) as exc:
            await razorpay_webhook(req, signature="bad_sig", event_id="evt_1", db=db)
        assert exc.value.status_code == 401

        # Missing event_id
        with pytest.raises(HTTPException) as exc:
            await razorpay_webhook(req, signature="valid_sig", event_id=None, db=db)
        assert exc.value.status_code == 400

        # Duplicate event_id idempotency
        body = json.dumps({"event": "payment.unknown"}).encode()
        req = await make_req(body)
        res1 = await razorpay_webhook(req, signature="valid_sig", event_id="evt_duplicate", db=db)
        assert res1["status"] == "ignored"
        res2 = await razorpay_webhook(req, signature="valid_sig", event_id="evt_duplicate", db=db)
        assert res2["status"] == "already_processed"

        # Payment captured for active order
        order = OrderORM(
            order_id="SP-WH-1", tenant_id="default", customer_id="web-cust1",
            product_id="prod-101", product_name="Linen Shirt", quantity=1, unit_price=1500, status="pending_payment",
            razorpay_order_id="order_rzp_wh", stock_restored=False, created_at=utcnow()
        )
        db.add(order)
        db.commit()

        captured_body = json.dumps({
            "event": "payment.captured",
            "payload": {"payment": {"entity": {"order_id": "order_rzp_wh", "id": "pay_wh_1", "amount": 150000, "currency": "INR"}}}
        }).encode()
        res_cap = await razorpay_webhook(await make_req(captured_body), signature="valid_sig", event_id="evt_cap", db=db)
        assert res_cap["status"] == "processed"
        db.refresh(order)
        assert order.status == "paid"

        # Payment failed restores stock
        order_fail = OrderORM(
            order_id="SP-WH-FAIL", tenant_id="default", customer_id="web-cust1",
            product_id="prod-101", product_name="Linen Shirt", quantity=2, unit_price=1500, status="pending_payment",
            razorpay_order_id="order_rzp_fail", stock_restored=False, created_at=utcnow()
        )
        db.add(order_fail)
        item = db.query(InventoryItemORM).filter_by(product_id="prod-101").one()
        item.quantity -= 2
        db.commit()

        failed_body = json.dumps({
            "event": "payment.failed",
            "payload": {"payment": {"entity": {"order_id": "order_rzp_fail", "id": "pay_fail"}}}
        }).encode()
        res_fail = await razorpay_webhook(await make_req(failed_body), signature="valid_sig", event_id="evt_fail", db=db)
        assert res_fail["status"] == "processed"
        db.refresh(order_fail)
        assert order_fail.status == "payment_failed"
        db.refresh(item)
        assert item.quantity == 10

        # Late payment after stock restored marks payment_review and escalates
        order_late = OrderORM(
            order_id="SP-WH-LATE", tenant_id="default", customer_id="web-cust1",
            product_id="prod-101", product_name="Linen Shirt", quantity=1, unit_price=1500, status="cancelled",
            razorpay_order_id="order_rzp_late", stock_restored=True, created_at=utcnow()
        )
        db.add(order_late)
        db.commit()

        late_body = json.dumps({
            "event": "payment.captured",
            "payload": {"payment": {"entity": {"order_id": "order_rzp_late", "id": "pay_late", "amount": 150000, "currency": "INR"}}}
        }).encode()
        await razorpay_webhook(await make_req(late_body), signature="valid_sig", event_id="evt_late", db=db)
        db.refresh(order_late)
        assert order_late.status == "payment_review"
        escalation = db.query(WebhookOutboxORM).filter_by(event_key="late-payment:evt_late").one()
        assert "Payment arrived after stock reservation expired" in escalation.payload


def test_order_fulfillment_and_shipping_edges(memory_db, monkeypatch):
    sessions, _ = memory_db
    with sessions() as db:
        # 404 for missing order
        with pytest.raises(HTTPException) as exc:
            create_fulfillment("SP-MISSING", FulfillmentPayload(package_length_cm=10, package_breadth_cm=10, package_height_cm=10, package_weight_kg=1), None, db)
        assert exc.value.status_code == 404

        order = OrderORM(
            order_id="SP-UNPAID", tenant_id="default", customer_id="web-1",
            product_id="prod-101", product_name="Linen Shirt", quantity=1, unit_price=1500, status="awaiting_payment"
        )
        db.add(order)
        db.commit()
        # 409 for non-paid order
        with pytest.raises(HTTPException) as exc:
            create_fulfillment("SP-UNPAID", FulfillmentPayload(package_length_cm=10, package_breadth_cm=10, package_height_cm=10, package_weight_kg=1), None, db)
        assert exc.value.status_code == 409

        # Missing city/state
        order.status = "paid"
        db.commit()
        with pytest.raises(HTTPException) as exc:
            create_fulfillment("SP-UNPAID", FulfillmentPayload(package_length_cm=10, package_breadth_cm=10, package_height_cm=10, package_weight_kg=1), None, db)
        assert exc.value.status_code == 422


# ==============================================================================
# 3. META WEBHOOK & STATUS (api/routes_meta.py)
# ==============================================================================

def test_verify_meta_webhook():
    with patch("core.config.settings.META_WEBHOOK_VERIFY_TOKEN", "my_verify_token"):
        assert verify_meta_webhook(mode="subscribe", token="my_verify_token", challenge="12345") == "12345"
        with pytest.raises(HTTPException) as exc:
            verify_meta_webhook(mode="subscribe", token="wrong_token", challenge="12345")
        assert exc.value.status_code == 403

    with patch("core.config.settings.META_WEBHOOK_VERIFY_TOKEN", ""):
        with pytest.raises(HTTPException) as exc:
            verify_meta_webhook(mode="subscribe", token="token", challenge="12345")
        assert exc.value.status_code == 503


def test_apply_delivery_statuses(memory_db):
    sessions, _ = memory_db
    with sessions() as db:
        msg = MessageORM(
            message_id="msg-1", tenant_id="default", conversation_id=1,
            sender="agent", text="Hello",
            provider_message_id="prov-msg-1", delivery_status="sent"
        )
        db.add(msg)
        db.commit()

        payload = {
            "entry": [{"changes": [{"value": {"statuses": [
                {"id": "prov-msg-1", "status": "delivered"},
                {"id": "unknown-id", "status": "read"},
            ]}}]}]
        }
        updated = _apply_delivery_statuses(payload, db)
        assert updated == 1
        db.refresh(msg)
        assert msg.delivery_status == "delivered"


@pytest.mark.asyncio
async def test_receive_meta_webhook_flow(memory_db, monkeypatch):
    sessions, _ = memory_db
    monkeypatch.setattr("core.meta.meta_cloud.verify_signature", lambda body, sig: sig == "sha256=valid")

    async def make_req(body: bytes):
        req = MagicMock(spec=Request)
        req.body = AsyncMock(return_value=body)
        return req

    with sessions() as db:
        # Invalid signature
        with pytest.raises(HTTPException) as exc:
            await receive_meta_webhook(await make_req(b"{}"), signature="bad", db=db)
        assert exc.value.status_code == 401

        # Ambiguous tenant mapping
        db.add(TenantORM(id="second-tenant", name="Second", slug="second", encrypted_settings="", meta_phone_number_id="phone-999"))
        db.commit()
        payload = {"entry": [{"id": "page-123", "changes": [{"value": {"metadata": {"phone_number_id": "phone-999"}}}]}]}
        with pytest.raises(HTTPException) as exc:
            await receive_meta_webhook(await make_req(json.dumps(payload).encode()), signature="sha256=valid", db=db)
        assert exc.value.status_code == 409


def test_meta_integration_status_and_sync_media(monkeypatch):
    monkeypatch.setattr("core.meta.MetaCloudAPI.webhook_configured", property(lambda self: True))
    monkeypatch.setattr("api.routes_meta.tenant_setting", lambda k: "mock_val")
    status = meta_integration_status()
    assert status["webhook"] is True
    assert status["whatsapp"] is True
    assert status["instagram"] is True

    # sync_instagram_catalog
    monkeypatch.setattr("core.meta.meta_cloud.recent_instagram_media", lambda: [{"caption": "Look #PROD101"}])
    monkeypatch.setattr("api.agent_scheduler.sync_instagram_media", lambda media: 1)
    res = sync_instagram_catalog()
    assert res["media_checked"] == 1
    assert res["products_matched"] == 1

    # Exception in sync
    def mock_fail(): raise RuntimeError("Meta network error")
    monkeypatch.setattr("core.meta.meta_cloud.recent_instagram_media", mock_fail)
    with pytest.raises(HTTPException) as exc:
        sync_instagram_catalog()
    assert exc.value.status_code == 502


# ==============================================================================
# 4. AGENT SCHEDULER (api/agent_scheduler.py)
# ==============================================================================

def test_normalize_sku():
    assert _normalize_sku("SUMMER-TOP-101") == "summertop101"
    assert _normalize_sku("#PROD_99!") == "prod99"


def test_sync_instagram_media_and_alerts(memory_db):
    sessions, _ = memory_db
    media = [{"caption": "Check out our new #PROD101 shirt!"}]
    matched = sync_instagram_media(media, session_factory=sessions)
    assert matched == 1

    with sessions() as db:
        item = db.query(InventoryItemORM).filter_by(product_id="prod-101").one()
        assert item.posted_on_instagram is True

        # When quantity is 0, alert is created
        item.quantity = 0
        db.commit()
        sync_instagram_media(media, session_factory=sessions)
        alert = db.query(InventoryAlertORM).filter_by(product_id="prod-101", type="posted_but_out_of_stock").first()
        assert alert is not None
        assert not alert.resolved


def test_sweep_and_dispatch_inventory(memory_db):
    sessions, _ = memory_db
    with sessions() as db:
        item = db.query(InventoryItemORM).filter_by(product_id="prod-101").one()
        item.quantity = 2  # <= low_stock_threshold (3)
        db.commit()

    class MockOrchestrator:
        def process_event(self, event):
            return AgentAction(agent="inventory", intent=Intent.stock_query, product_id="prod-101",
                               response_text="Restock urgently", escalate=True, escalation_reason="Critical low stock")

    app = SimpleNamespace(state=SimpleNamespace(orchestrator=MockOrchestrator()))
    dispatched = _sweep_and_dispatch_inventory(app)
    assert dispatched == 1

    with sessions() as db:
        alert = db.query(InventoryAlertORM).filter_by(product_id="prod-101", type="low_stock").one()
        assert alert.dispatched_at is not None
        outbox = db.query(WebhookOutboxORM).filter_by(event_key=f"inventory-alert:{alert.id}").one()
        assert outbox.event_type == "seller_escalation"
        assert "Critical low stock" in outbox.payload


# ==============================================================================
# 5. META WORKER (api/meta_worker.py)
# ==============================================================================

def test_outbox_claim_one_and_reclaim_stuck(memory_db):
    sessions, _ = memory_db
    with sessions() as db:
        # Create an event stuck in processing from 10 minutes ago
        old_time = utcnow() - timedelta(minutes=10)
        event = WebhookOutboxORM(
            tenant_id="default", event_key="stuck-1", event_type="seller_escalation",
            payload="{}", status="processing", claimed_at=old_time, available_at=old_time, attempts=1
        )
        db.add(event)
        db.commit()

        claimed = _claim_one(db)
        assert claimed is not None
        assert claimed.event_key == "stuck-1"
        assert claimed.attempts == 2


def test_process_meta_message_flow(memory_db, monkeypatch):
    sessions, _ = memory_db
    with sessions() as db:
        conv = ConversationORM(id=1, tenant_id="default", customer_id="wa_cust_1", channel="whatsapp",
                               opted_out=False, last_customer_message_at=utcnow() - timedelta(hours=25))
        db.add(conv)
        reply = MessageORM(id=1, message_id="reply-1", tenant_id="default", conversation_id=1,
                           sender="agent", text="Hello back", delivery_status="pending")
        db.add(reply)
        event = WebhookOutboxORM(
            id=1, tenant_id="default", event_key="msg-1", event_type="meta_message",
            payload=json.dumps({"channel": "whatsapp", "customer_id": "wa_cust_1", "message_id": "in-1", "text": "Hi"}),
            status="processing"
        )
        db.add(event)
        db.commit()

        monkeypatch.setattr("api.meta_worker.process_incoming_message",
                            lambda msg, req, db: {"reply_message_id": "reply-1", "conversation_id": 1})
        template_sent = []
        monkeypatch.setattr("core.meta.meta_cloud.send_whatsapp_template",
                            lambda cust, txt: template_sent.append((cust, txt)) or {"messages": [{"id": "prov_wa_1"}]})

        _process_meta_message(MagicMock(), event, db)
        assert len(template_sent) == 1
        db.refresh(event)
        assert event.status == "processed"
        db.refresh(reply)
        assert reply.provider_message_id == "prov_wa_1"
        assert reply.delivery_status == "sent"


# ==============================================================================
# 6. STANDALONE WORKER (api/worker.py)
# ==============================================================================

@pytest.mark.asyncio
async def test_worker_run_production_postgres_check(monkeypatch):
    monkeypatch.setattr("core.config.settings.APP_ENV", "production")
    monkeypatch.setattr("core.config.Settings.validate_production", MagicMock())
    monkeypatch.setattr("api.worker.engine.dialect", SimpleNamespace(name="sqlite"))

    with pytest.raises(RuntimeError, match="Production worker requires PostgreSQL"):
        await worker_mod.run()


@pytest.mark.asyncio
async def test_worker_run_dev_mock_inventory(monkeypatch):
    monkeypatch.setattr("core.config.settings.APP_ENV", "development")
    monkeypatch.setattr("core.config.settings.USE_MOCKS", True)
    monkeypatch.setattr("api.worker.init_db", MagicMock())

    gather_calls = []
    async def mock_gather(*args):
        gather_calls.append(args)
        for arg in args:
            if asyncio.iscoroutine(arg):
                await arg
        return []

    async def noop(*args, **kwargs):
        pass

    monkeypatch.setattr("asyncio.gather", mock_gather)
    monkeypatch.setattr("api.worker.outbox_worker", noop)
    monkeypatch.setattr("api.worker.agent_scheduler", noop)
    monkeypatch.setattr("api.worker.order_expiry_scheduler", noop)
    monkeypatch.setattr("api.worker.webhook_worker_loop", noop)

    await worker_mod.run()
    assert len(gather_calls) == 1


# ==============================================================================
# 7. ADDITIONAL COVERAGE BOOSTERS
# ==============================================================================

def test_run_tenant_sweep_and_scheduler(memory_db, monkeypatch):
    sessions, _ = memory_db
    app = SimpleNamespace(state=SimpleNamespace(orchestrator=MagicMock()))

    anonymized = []
    monkeypatch.setattr("api.routes_privacy.anonymize_expired_customer_data",
                        lambda db, days: anonymized.append(days))
    monkeypatch.setattr("core.meta.meta_cloud.recent_instagram_media",
                        lambda: [{"caption": "#PROD101"}])
    monkeypatch.setattr("api.agent_scheduler.sync_instagram_media", lambda media: 1)

    _run_tenant_sweep(app, "default", poll_instagram=True, retention_days=365)
    assert len(anonymized) == 1
    assert anonymized[0] == 365


def test_sweep_resolves_restocked_inventory(memory_db):
    sessions, _ = memory_db
    with sessions() as db:
        # Add an unresolved low_stock alert, but item has stock = 10 > low_stock_threshold (3)
        alert = InventoryAlertORM(
            tenant_id="default", product_id="prod-101", type="low_stock",
            message="Old low stock", resolved=False
        )
        db.add(alert)
        db.commit()

    app = SimpleNamespace(state=SimpleNamespace(orchestrator=MagicMock()))
    _sweep_and_dispatch_inventory(app)

    with sessions() as db:
        refreshed = db.query(InventoryAlertORM).filter_by(product_id="prod-101", type="low_stock").one()
        assert refreshed.resolved is True
        assert refreshed.resolved_at is not None


def test_process_meta_message_opt_out_and_instagram(memory_db, monkeypatch):
    sessions, _ = memory_db
    with sessions() as db:
        conv = ConversationORM(id=2, tenant_id="default", customer_id="insta_cust_1", channel="instagram",
                               opted_out=False, last_customer_message_at=utcnow())
        db.add(conv)
        reply = MessageORM(id=2, message_id="reply-2", tenant_id="default", conversation_id=2,
                           sender="agent", text="Insta reply", delivery_status="pending")
        db.add(reply)
        event = WebhookOutboxORM(
            id=2, tenant_id="default", event_key="msg-2", event_type="meta_message",
            payload=json.dumps({"channel": "instagram", "customer_id": "insta_cust_1", "message_id": "in-2", "text": "Hi"}),
            status="processing"
        )
        db.add(event)
        db.commit()

        # Opted out result
        monkeypatch.setattr("api.meta_worker.process_incoming_message",
                            lambda msg, req, db: {"opted_out": True})
        _process_meta_message(MagicMock(), event, db)
        db.refresh(event)
        assert event.status == "processed"

        # Instagram channel sends text
        event.status = "processing"
        db.commit()
        monkeypatch.setattr("api.meta_worker.process_incoming_message",
                            lambda msg, req, db: {"reply_message_id": "reply-2", "conversation_id": 2})
        text_sent = []
        monkeypatch.setattr("core.meta.meta_cloud.send_text",
                            lambda ch, cust, txt: text_sent.append((ch, cust, txt)) or {"messages": [{"id": "prov_insta_1"}]})

        _process_meta_message(MagicMock(), event, db)
        assert len(text_sent) == 1
        assert text_sent[0][0] == "instagram"
        db.refresh(reply)
        assert reply.delivery_status == "sent"


@pytest.mark.asyncio
async def test_order_expiry_scheduler_single_pass(monkeypatch):
    calls = []
    def mock_expire(db):
        calls.append(True)
        raise RuntimeError("Stop loop")

    monkeypatch.setattr("api.routes_orders.expire_unpaid_orders", mock_expire)
    monkeypatch.setattr("asyncio.sleep", AsyncMock(side_effect=asyncio.CancelledError))

    with pytest.raises(asyncio.CancelledError):
        await order_expiry_scheduler()
    assert len(calls) >= 1


@pytest.mark.asyncio
async def test_outbox_worker_single_pass(monkeypatch):
    calls = []
    def mock_run(app):
        calls.append(True)
        return 0

    monkeypatch.setattr("api.meta_worker.run_outbox_batch", mock_run)
    monkeypatch.setattr("asyncio.sleep", AsyncMock(side_effect=asyncio.CancelledError))

    with pytest.raises(asyncio.CancelledError):
        await outbox_worker(MagicMock())
    assert len(calls) >= 1


def test_order_shipping_full_lifecycle_and_edges(memory_db, monkeypatch):
    sessions, _ = memory_db
    with sessions() as db:
        order = OrderORM(
            order_id="SP-SHIP-EDGES", tenant_id="default", customer_id="web-1",
            customer_name="Alice", customer_phone="9876543210", customer_email="alice@test.com",
            shipping_address="123 Street", shipping_city="Bengaluru", shipping_state="Karnataka",
            postal_code="560001", product_id="prod-101", product_name="Linen Shirt",
            quantity=1, unit_price=1500, status="paid"
        )
        db.add(order)
        db.commit()

        # retry_order_label: 409 if no shipment_id
        with pytest.raises(HTTPException) as exc:
            retry_order_label("SP-SHIP-EDGES", None, db)
        assert exc.value.status_code == 409

        # schedule_shipment_pickup: 409 if no awb_code
        order.shipment_id = "ship-1"
        db.commit()
        with pytest.raises(HTTPException) as exc:
            schedule_shipment_pickup("SP-SHIP-EDGES", None, db)
        assert exc.value.status_code == 409

        # retry_order_label: 409 if no awb_code
        with pytest.raises(HTTPException) as exc:
            retry_order_label("SP-SHIP-EDGES", None, db)
        assert exc.value.status_code == 409

        # retry_order_label: 502 on ShippingProviderError
        order.awb_code = "awb-1"
        db.commit()
        monkeypatch.setattr("api.routes_orders.shiprocket.generate_label",
                            MagicMock(side_effect=ShippingProviderError("Label service down")))
        with pytest.raises(HTTPException) as exc:
            retry_order_label("SP-SHIP-EDGES", None, db)
        assert exc.value.status_code == 502

        # schedule_shipment_pickup: returns immediately if already scheduled
        order.status = "pickup_scheduled"
        db.commit()
        res = schedule_shipment_pickup("SP-SHIP-EDGES", None, db)
        assert res["status"] == "pickup_scheduled"

        # schedule_shipment_pickup: 502 on ShippingProviderError
        order.status = "courier_assigned"
        db.commit()
        monkeypatch.setattr("api.routes_orders.shiprocket.schedule_pickup",
                            MagicMock(side_effect=ShippingProviderError("Pickup unavailable")))
        with pytest.raises(HTTPException) as exc:
            schedule_shipment_pickup("SP-SHIP-EDGES", None, db)
        assert exc.value.status_code == 502

        # track_shipment: 502 on ShippingProviderError
        monkeypatch.setattr("api.routes_orders.shiprocket.track_awb",
                            MagicMock(side_effect=ShippingProviderError("Tracking offline")))
        with pytest.raises(HTTPException) as exc:
            track_shipment("SP-SHIP-EDGES", None, db)
        assert exc.value.status_code == 502


def test_list_orders_filtering(memory_db):
    sessions, _ = memory_db
    with sessions() as db:
        orders = list_orders(customer_id="web-cust1", limit=10, offset=0, _seller=None, db=db)
        assert isinstance(orders, list)


@pytest.mark.asyncio
async def test_razorpay_webhook_payload_and_amount_checks(memory_db, monkeypatch):
    sessions, _ = memory_db
    monkeypatch.setattr("api.routes_orders.razorpay_gateway.verify_webhook_signature", lambda b, s: True)

    async def make_req(body: bytes):
        req = MagicMock(spec=Request)
        req.body = AsyncMock(return_value=body)
        return req

    with sessions() as db:
        # > 1MB payload
        big_body = b"x" * (1024 * 1024 + 5)
        with pytest.raises(HTTPException) as exc:
            await razorpay_webhook(await make_req(big_body), signature="valid", event_id="evt_big", db=db)
        assert exc.value.status_code == 413

        # Invalid json
        with pytest.raises(HTTPException) as exc:
            await razorpay_webhook(await make_req(b"not-json"), signature="valid", event_id="evt_bad_json", db=db)
        assert exc.value.status_code == 400

        # Mismatched amount
        order = OrderORM(
            order_id="SP-AMT-CHECK", tenant_id="default", customer_id="web-1",
            product_id="prod-101", product_name="Linen Shirt", quantity=1, unit_price=1500,
            status="pending_payment", razorpay_order_id="order_amt_1"
        )
        db.add(order)
        db.commit()

        bad_amt_body = json.dumps({
            "event": "payment.captured",
            "payload": {"payment": {"entity": {"order_id": "order_amt_1", "id": "p1", "amount": 999, "currency": "INR"}}}
        }).encode()
        with pytest.raises(HTTPException) as exc:
            await razorpay_webhook(await make_req(bad_amt_body), signature="valid", event_id="evt_bad_amt", db=db)
        assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_meta_webhook_payload_limits(memory_db, monkeypatch):
    sessions, _ = memory_db
    monkeypatch.setattr("core.meta.meta_cloud.verify_signature", lambda b, s: True)

    async def make_req(body: bytes):
        req = MagicMock(spec=Request)
        req.body = AsyncMock(return_value=body)
        return req

    with sessions() as db:
        # > 1MB payload
        big_body = b"x" * (1024 * 1024 + 5)
        with pytest.raises(HTTPException) as exc:
            await receive_meta_webhook(await make_req(big_body), signature="valid", db=db)
        assert exc.value.status_code == 413

        # Invalid json
        with pytest.raises(HTTPException) as exc:
            await receive_meta_webhook(await make_req(b"not json"), signature="valid", db=db)
        assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_agent_scheduler_loop_runs_and_handles_errors(monkeypatch):
    sweep_calls = []
    def mock_sweep(app, tenant_id, poll_instagram, retention_days):
        sweep_calls.append((tenant_id, poll_instagram, retention_days))
        if tenant_id == "tenant-error":
            raise MetaProviderError("Meta API down")
        if tenant_id == "tenant-fatal":
            raise RuntimeError("Fatal crash")

    monkeypatch.setattr("api.agent_scheduler._run_tenant_sweep", mock_sweep)
    
    # Mock db to return tenants
    class MockTenant:
        def __init__(self, tid):
            self.id = tid

    class MockQuery:
        def all(self):
            return [MockTenant("t1"), MockTenant("tenant-error"), MockTenant("tenant-fatal")]

    class MockSession:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def query(self, *args):
            return MockQuery()

    monkeypatch.setattr("api.agent_scheduler.SessionLocal", lambda: MockSession())
    monkeypatch.setattr("asyncio.sleep", AsyncMock(side_effect=[None, asyncio.CancelledError]))

    app = SimpleNamespace(state=SimpleNamespace())
    with pytest.raises(asyncio.CancelledError):
        await agent_scheduler(app)
    assert len(sweep_calls) == 3


def test_restore_unpaid_order_stock_already_claimed(memory_db):
    sessions, _ = memory_db
    with sessions() as db:
        order = OrderORM(
            order_id="SP-RESTORE-FAIL", tenant_id="default", customer_id="web-1",
            product_id="prod-101", product_name="Linen Shirt", quantity=1, unit_price=1500,
            status="paid", stock_restored=True
        )
        db.add(order)
        db.commit()

        # Should return False because order is already paid/stock_restored
        restored = restore_unpaid_order_stock(db, order, "cancelled")
        assert restored is False


def test_create_order_with_razorpay_error(memory_db, monkeypatch):
    sessions, _ = memory_db
    monkeypatch.setattr("core.payments.RazorpayGateway.configured", property(lambda self: True))
    monkeypatch.setattr("api.routes_orders.tenant_setting", lambda k: "mock_key")
    monkeypatch.setattr("api.routes_orders.razorpay_gateway.create_order",
                        MagicMock(side_effect=PaymentProviderError("Gateway unavailable")))

    payload = PlaceOrderPayload(
        product_id="prod-101", quantity=1, customer_id="web-01234567890123456789012345678901",
        customer_name="Test Buyer", customer_phone="9876543210", shipping_address="123 Road", postal_code="560001"
    )
    req = MagicMock(spec=Request)
    req.client = SimpleNamespace(host="127.0.0.1")

    with sessions() as db:
        inv = SQLiteInventoryService(session_factory=sessions)
        with pytest.raises(HTTPException) as exc:
            create_order(payload, req, db=db, inventory=inv)
        assert exc.value.status_code == 502
        # Order should be cleaned up
        assert db.query(OrderORM).filter_by(customer_name="Test Buyer").first() is None


@pytest.mark.asyncio
async def test_razorpay_webhook_payment_link_paid(memory_db, monkeypatch):
    sessions, _ = memory_db
    monkeypatch.setattr("api.routes_orders.razorpay_gateway.verify_webhook_signature", lambda b, s: True)

    async def make_req(body: bytes):
        req = MagicMock(spec=Request)
        req.body = AsyncMock(return_value=body)
        return req

    with sessions() as db:
        order = OrderORM(
            order_id="SP-LINK-WH", tenant_id="default", customer_id="web-1",
            product_id="prod-101", product_name="Linen Shirt", quantity=1, unit_price=1500,
            status="pending_payment", razorpay_payment_link_id="plink_123",
            stock_restored=False, created_at=utcnow()
        )
        db.add(order)
        db.commit()

        body = json.dumps({
            "event": "payment_link.paid",
            "payload": {
                "payment_link": {"entity": {
                    "id": "plink_123", "reference_id": "SP-LINK-WH",
                    "amount": 150000, "currency": "INR"
                }},
                "payment": {"entity": {"id": "pay_link_captured_1"}}
            }
        }).encode()

        res = await razorpay_webhook(await make_req(body), signature="valid", event_id="evt_plink_1", db=db)
        assert res["status"] == "processed"
        db.refresh(order)
        assert order.status == "paid"
        assert order.razorpay_payment_id == "pay_link_captured_1"


