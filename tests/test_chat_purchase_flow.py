"""Comprehensive tests for chat purchase flow:
- Step-by-step chat collection (name, phone, address, PIN) with validation and cancellation
- Order creation with Razorpay UPI payment link
- Confirmation strictly upon verified signed webhook (never tell customer order is placed before payment)
- Customer status messages (paid, shipped, tracking, expired)
- Reservation expiry for unpaid orders (TTL worker releases stock and notifies)
- Double-click protection with idempotency keys
- Duplicate webhook handling (X-Razorpay-Event-Id idempotency)
- Out-of-stock race condition prevention
- Auth and per-tenant rate limits on order endpoints
"""

import hmac
import hashlib
import json
import re
import threading
import time
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

from agents.commerce.agent import CommerceDecision, ConversationalCommerceAgent
from agents.inventory.service import SQLiteInventoryService
from api.main import app
from api.routes_chat import process_incoming_message
from api.routes_orders import (
    FulfillmentPayload,
    PlaceOrderPayload,
    create_fulfillment,
    create_order,
    expire_unpaid_orders,
    list_orders,
    order_payload,
    place_order_record,
    razorpay_webhook,
    restore_unpaid_order_stock,
    send_customer_order_status_message,
)
from core.config import settings
from core.interfaces import StockStatus
from core.payments import PaymentProviderError, razorpay_gateway
from core.rate_limit import get_tenant_rate_key, limiter
from core.schemas import AgentAction, IncomingMessage, Intent, Product
from core.time import utcnow
from db.agent_models import WebhookOutboxORM
from db.base import Base, SessionLocal, engine
from db.conversation_models import ConversationORM, MessageORM, OrderORM
from db.inventory_models import InventoryAuditORM, InventoryItemORM, ProductORM
from db.security_models import RazorpayEventORM
from db.tenant_scope import current_tenant_id
from scripts.seed_db import seed_database


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def clean_db():
    """In-memory SQLite database seeded with default catalog."""
    test_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(test_engine)
    session_factory = sessionmaker(bind=test_engine, expire_on_commit=False)
    db = session_factory()
    seed_database(db_session=db)
    inventory = SQLiteInventoryService(session_factory=session_factory)
    yield db, inventory, session_factory
    db.close()
    Base.metadata.drop_all(test_engine)


@pytest.fixture
def client_app():
    """TestClient wired to FastAPI app with mock orchestrator and seller credentials."""
    prev_token = settings.SELLER_API_TOKEN
    settings.SELLER_API_TOKEN = "test-seller-token"
    Base.metadata.create_all(bind=engine)

    with TestClient(app) as test_client:
        test_client.headers.update({
            "Authorization": "Bearer test-seller-token",
            "X-Tenant-ID": "default",
        })
        yield test_client

    with SessionLocal() as db:
        db.query(MessageORM).delete()
        db.query(ConversationORM).delete()
        db.query(OrderORM).delete()
        db.query(WebhookOutboxORM).delete()
        db.query(RazorpayEventORM).delete()
        db.commit()
    settings.SELLER_API_TOKEN = prev_token


# ---------------------------------------------------------------------------
# 1. Step-by-step chat purchase flow with validations & webhook confirmation
# ---------------------------------------------------------------------------

def test_chat_purchase_flow_step_by_step_and_confirm_on_webhook(clean_db, monkeypatch):
    db, inventory, _ = clean_db

    # Configure mock Razorpay
    cfg = {
        "RAZORPAY_KEY_ID": "rzp_test_key",
        "RAZORPAY_KEY_SECRET": "rzp_test_secret",
        "RAZORPAY_WEBHOOK_SECRET": "webhook_secret_123",
        "ORDER_EXPIRY_MINUTES": 15,
        "STORE_NAME": "Lumina Jewelry",
    }
    monkeypatch.setattr("core.tenants.tenant_setting", lambda k: cfg.get(k))
    monkeypatch.setattr("api.routes_chat.tenant_setting", lambda k: cfg.get(k))
    monkeypatch.setattr("api.routes_orders.tenant_setting", lambda k: cfg.get(k))
    monkeypatch.setattr("core.payments.tenant_setting", lambda k: cfg.get(k))
    monkeypatch.setattr("api.routes_orders.razorpay_gateway.verify_webhook_signature", lambda b, s: True)
    monkeypatch.setattr("core.payments.RazorpayGateway.configured", property(lambda self: True))

    def mock_create_plink(internal_order_id, amount_paise, description, customer_name=None, customer_phone=None):
        return {
            "id": f"plink_{internal_order_id}",
            "short_url": f"https://rzp.io/i/{internal_order_id}",
            "amount": amount_paise,
            "status": "created",
        }
    monkeypatch.setattr("api.routes_orders.razorpay_gateway.create_payment_link", mock_create_plink)
    monkeypatch.setattr("api.routes_chat.razorpay_gateway.create_payment_link", mock_create_plink)

    agent = ConversationalCommerceAgent()

    # Conversation state starts with active product
    state = {
        "active_product_id": "prod-101",
        "quantity": 1,
        "pending_question": None,
        "checkout_step": None,
    }

    def make_msg(text):
        return IncomingMessage(
            message_id="msg-1", customer_id="web-01234567890123456789012345678901",
            channel="website", text=text, timestamp=utcnow(),
        )

    # Turn 1: Customer requests to buy
    msg_buy = make_msg("I'll take it in size 7")
    action1 = agent.handle_message(msg_buy, inventory, state=dict(state))
    assert action1.intent == Intent.stock_query
    state = action1.conversation_state
    assert state["pending_question"] == "confirm_order"

    # Turn 2: Customer confirms ("yes")
    msg_confirm = make_msg("yes")
    action2 = agent.handle_message(msg_confirm, inventory, state=dict(state))
    assert action2.intent == Intent.order_request
    assert "full name" in action2.response_text.lower()
    state = action2.conversation_state
    assert state["checkout_step"] == "need_name"

    # Turn 3: Customer enters invalid name ("1")
    msg_invalid_name = make_msg("1")
    action3_inv = agent.handle_message(msg_invalid_name, inventory, state=dict(state))
    assert "please provide your full name" in action3_inv.response_text.lower()
    assert action3_inv.conversation_state["checkout_step"] == "need_name"

    # Turn 3b: Customer enters valid name ("Aditi Roy")
    msg_valid_name = make_msg("Aditi Roy")
    action3 = agent.handle_message(msg_valid_name, inventory, state=dict(state))
    assert "10-digit mobile number" in action3.response_text.lower()
    state = action3.conversation_state
    assert state["checkout_name"] == "Aditi Roy"
    assert state["checkout_step"] == "need_phone"

    # Turn 4: Customer enters invalid phone ("12345")
    msg_invalid_phone = make_msg("12345")
    action4_inv = agent.handle_message(msg_invalid_phone, inventory, state=dict(state))
    assert "valid 10-digit indian mobile number" in action4_inv.response_text.lower()
    assert action4_inv.conversation_state["checkout_step"] == "need_phone"

    # Turn 4b: Customer enters valid phone ("+91 9876543210")
    msg_valid_phone = make_msg("+91 9876543210")
    action4 = agent.handle_message(msg_valid_phone, inventory, state=dict(state))
    assert "complete delivery address" in action4.response_text.lower()
    state = action4.conversation_state
    assert state["checkout_phone"] == "9876543210"
    assert state["checkout_step"] == "need_address"

    # Turn 5: Customer enters invalid address ("Home")
    msg_invalid_addr = make_msg("Home")
    action5_inv = agent.handle_message(msg_invalid_addr, inventory, state=dict(state))
    assert "at least 8 characters" in action5_inv.response_text.lower()
    assert action5_inv.conversation_state["checkout_step"] == "need_address"

    # Turn 5b: Customer enters valid address ("Flat 402, Sunshine Apts, Indiranagar, Bengaluru")
    msg_valid_addr = make_msg("Flat 402, Sunshine Apts, Indiranagar, Bengaluru")
    action5 = agent.handle_message(msg_valid_addr, inventory, state=dict(state))
    assert "pin code" in action5.response_text.lower()
    state = action5.conversation_state
    assert state["checkout_address"] == "Flat 402, Sunshine Apts, Indiranagar, Bengaluru"
    assert state["checkout_step"] == "need_pin"

    # Turn 6: Customer enters invalid PIN ("012345")
    msg_invalid_pin = make_msg("012345")
    action6_inv = agent.handle_message(msg_invalid_pin, inventory, state=dict(state))
    assert "valid 6-digit indian pin code" in action6_inv.response_text.lower()
    assert action6_inv.conversation_state["checkout_step"] == "need_pin"

    # Turn 6b: Customer enters valid PIN ("560038")
    msg_valid_pin = make_msg("560038")
    action6 = agent.handle_message(msg_valid_pin, inventory, state=dict(state))
    state = action6.conversation_state
    assert state["checkout_pin"] == "560038"
    assert state["checkout_step"] == "ready_to_create_order"

    # Test processing in process_incoming_message (chat webhook endpoint)
    # Simulate conversation in DB
    conv = ConversationORM(
        customer_id="web-01234567890123456789012345678901",
        channel="website",
        state=state,
    )
    db.add(conv)
    db.commit()

    fake_app = MagicMock()
    fake_app.state = MagicMock()
    fake_app.state.inventory_service = inventory
    mock_orch = MagicMock()
    mock_orch.process_event = MagicMock(return_value=action6)
    fake_app.state.orchestrator = mock_orch

    req = Request({
        "type": "http", "http_version": "1.1", "method": "POST", "scheme": "https",
        "path": "/webhook/message", "raw_path": b"/webhook/message", "query_string": b"",
        "headers": [], "server": ("test", 443), "client": ("127.0.0.1", 1234), "app": fake_app,
    })

    result = process_incoming_message(msg_valid_pin, req, db)
    resp_text = result["action"]["response_text"]
    order_id = result["action"]["order_id"]

    # CRITICAL INVARIANT: Never tell a customer an order is placed before payment is confirmed!
    assert "reserved" in resp_text.lower()
    assert "placed and confirmed" not in resp_text.lower()
    assert "your order is placed" not in resp_text.lower()
    assert "complete your upi payment here" in resp_text.lower()
    assert order_id is not None

    # Check order persisted with status "pending_payment"
    order = db.query(OrderORM).filter_by(order_id=order_id).one()
    assert order.status == "pending_payment"
    assert order.customer_name == "Aditi Roy"
    assert order.customer_phone == "9876543210"
    assert order.shipping_address == "Flat 402, Sunshine Apts, Indiranagar, Bengaluru"
    assert order.postal_code == "560038"
    assert order.payment_url.startswith("https://rzp.io/i/")

    # Turn 7: Webhook confirms payment
    wh_payload = {
        "event": "payment_link.paid",
        "payload": {
            "payment_link": {
                "entity": {
                    "id": order.razorpay_payment_link_id,
                    "reference_id": order.order_id,
                    "amount": round(order.unit_price * order.quantity * 100),
                    "amount_paid": round(order.unit_price * order.quantity * 100),
                    "currency": "INR",
                    "status": "paid",
                }
            },
            "payment": {
                "entity": {
                    "id": "pay_test_captured_123",
                    "amount": round(order.unit_price * order.quantity * 100),
                    "currency": "INR",
                }
            }
        }
    }
    raw_wh = json.dumps(wh_payload).encode()
    wh_sig = hmac.new(b"webhook_secret_123", raw_wh, hashlib.sha256).hexdigest()

    async def make_wh_req():
        return Request({
            "type": "http", "http_version": "1.1", "method": "POST", "scheme": "https",
            "path": "/webhooks/razorpay", "raw_path": b"/webhooks/razorpay", "query_string": b"",
            "headers": [(b"x-razorpay-signature", wh_sig.encode()), (b"x-razorpay-event-id", b"evt_wh_001")],
            "server": ("test", 443), "client": ("127.0.0.1", 1234), "app": fake_app,
        })
    wh_req = Request({
        "type": "http", "http_version": "1.1", "method": "POST", "scheme": "https",
        "path": "/webhooks/razorpay", "raw_path": b"/webhooks/razorpay", "query_string": b"",
        "headers": [(b"x-razorpay-signature", wh_sig.encode()), (b"x-razorpay-event-id", b"evt_wh_001")],
        "server": ("test", 443), "client": ("127.0.0.1", 1234), "app": fake_app,
    })
    wh_req._body = raw_wh

    import asyncio
    wh_result = asyncio.run(razorpay_webhook(wh_req, signature=wh_sig, event_id="evt_wh_001", db=db))
    assert wh_result["status"] == "processed"

    # Order is now paid
    db.refresh(order)
    assert order.status == "paid"
    assert order.razorpay_payment_id == "pay_test_captured_123"

    # Status message was recorded in conversation
    status_msg = db.query(MessageORM).filter(
        MessageORM.conversation_id == conv.id,
        MessageORM.intent == "order_status",
    ).first()
    assert status_msg is not None
    assert "payment confirmed" in status_msg.text.lower()
    assert "now placed and confirmed" in status_msg.text.lower()


# ---------------------------------------------------------------------------
# 2. Checkout cancellation at any step
# ---------------------------------------------------------------------------

def test_checkout_cancellation(clean_db):
    _, inventory, _ = clean_db
    agent = ConversationalCommerceAgent()

    state = {
        "active_product_id": "prod-101",
        "checkout_step": "need_phone",
        "checkout_name": "Rohan",
        "pending_question": "checkout_phone",
    }
    msg_cancel = IncomingMessage(
        message_id="msg-c", customer_id="web-01234567890123456789012345678901",
        channel="website", text="cancel", timestamp=utcnow(),
    )
    action = agent.handle_message(msg_cancel, inventory, state=dict(state))
    assert action.intent == Intent.decline
    assert "cancelled" in action.response_text.lower()
    assert action.conversation_state["checkout_step"] is None
    assert action.conversation_state["checkout_name"] is None
    assert action.conversation_state["pending_question"] is None


# ---------------------------------------------------------------------------
# 3. Out-of-stock during checkout step
# ---------------------------------------------------------------------------

def test_out_of_stock_during_checkout(clean_db):
    db, inventory, _ = clean_db
    agent = ConversationalCommerceAgent()

    # Deplete stock of prod-101
    item = db.query(InventoryItemORM).filter_by(product_id="prod-101").one()
    item.quantity = 0
    db.commit()

    state = {
        "active_product_id": "prod-101",
        "checkout_step": "need_pin",
        "checkout_name": "Rohan",
        "checkout_phone": "9876543210",
        "checkout_address": "123 Street Bengaluru",
        "pending_question": "checkout_pin",
    }
    msg_pin = IncomingMessage(
        message_id="msg-p", customer_id="web-01234567890123456789012345678901",
        channel="website", text="560038", timestamp=utcnow(),
    )
    action = agent.handle_message(msg_pin, inventory, state=dict(state))
    assert action.escalate is True
    assert "out of stock" in action.response_text.lower()


# ---------------------------------------------------------------------------
# 4. Double-click protection via Idempotency-Key
# ---------------------------------------------------------------------------

def test_double_click_idempotency_key(clean_db, monkeypatch):
    db, inventory, _ = clean_db

    monkeypatch.setattr("core.payments.RazorpayGateway.configured", property(lambda self: True))
    monkeypatch.setattr("api.routes_orders.razorpay_gateway.create_order",
                        lambda internal_order_id, amount_paise: {"id": f"order_{internal_order_id}", "amount": amount_paise, "currency": "INR"})

    req = MagicMock(spec=Request)
    req.client = MagicMock(host="127.0.0.1")
    req.headers = {"Idempotency-Key": "idemp-key-double-click-99"}

    payload = PlaceOrderPayload(
        product_id="prod-101", quantity=1, customer_id="web-01234567890123456789012345678901",
        customer_name="Pooja Sharma", customer_phone="9876543210",
        shipping_address="12 MG Road Bangalore", postal_code="560001",
    )

    initial_stock = inventory.get_stock("prod-101").quantity

    # First click
    res1 = create_order(payload, req, db, inventory, idempotency_key="idemp-key-double-click-99")
    assert res1["order_id"].startswith("SP-")
    stock_after_first = inventory.get_stock("prod-101").quantity
    assert stock_after_first == initial_stock - 1

    # Second click (double-click with identical key)
    res2 = create_order(payload, req, db, inventory, idempotency_key="idemp-key-double-click-99")
    assert res2["order_id"] == res1["order_id"]
    stock_after_second = inventory.get_stock("prod-101").quantity
    # Stock must NOT be decremented a second time
    assert stock_after_second == stock_after_first


# ---------------------------------------------------------------------------
# 5. Duplicate webhook handling (X-Razorpay-Event-Id)
# ---------------------------------------------------------------------------

def test_duplicate_webhook_handling(clean_db, monkeypatch):
    db, inventory, _ = clean_db

    order = OrderORM(
        order_id="SP-DUP-WH-1", tenant_id="default",
        customer_id="web-01234567890123456789012345678901",
        product_id="prod-101", product_name="Ring", quantity=1, unit_price=1000,
        status="pending_payment", razorpay_order_id="order_dup_123", stock_restored=False,
        created_at=utcnow(),
    )
    db.add(order)
    db.commit()

    wh_payload = {
        "event": "payment.captured",
        "payload": {
            "payment": {
                "entity": {
                    "id": "pay_captured_dup",
                    "order_id": "order_dup_123",
                    "amount": 100000,
                    "currency": "INR",
                    "status": "captured",
                }
            }
        }
    }
    raw_wh = json.dumps(wh_payload).encode()
    wh_sig = hmac.new(b"secret_key", raw_wh, hashlib.sha256).hexdigest()

    monkeypatch.setattr("core.tenants.tenant_setting", lambda k: "secret_key" if k == "RAZORPAY_WEBHOOK_SECRET" else None)
    monkeypatch.setattr("api.routes_orders.razorpay_gateway.verify_webhook_signature", lambda body, sig: True)

    req = Request({
        "type": "http", "http_version": "1.1", "method": "POST", "scheme": "https",
        "path": "/webhooks/razorpay", "raw_path": b"/webhooks/razorpay", "query_string": b"",
        "headers": [(b"x-razorpay-signature", wh_sig.encode()), (b"x-razorpay-event-id", b"evt_dup_first")],
        "server": ("test", 443), "client": ("127.0.0.1", 1234), "app": MagicMock(),
    })
    req._body = raw_wh

    import asyncio
    # First delivery: processed
    res1 = asyncio.run(razorpay_webhook(req, signature=wh_sig, event_id="evt_dup_first", db=db))
    assert res1["status"] == "processed"
    db.refresh(order)
    assert order.status == "paid"

    # Second delivery with identical event_id: already_processed
    res2 = asyncio.run(razorpay_webhook(req, signature=wh_sig, event_id="evt_dup_first", db=db))
    assert res2["status"] == "already_processed"
    assert res2["event_id"] == "evt_dup_first"


# ---------------------------------------------------------------------------
# 6. Reservation expiry for unpaid orders (TTL worker releases stock and notifies)
# ---------------------------------------------------------------------------

def test_reservation_expiry_releases_stock_and_notifies(clean_db, monkeypatch):
    db, inventory, _ = clean_db

    initial_stock = inventory.get_stock("prod-101").quantity

    # Place an unpaid order
    order_dict = place_order_record(
        db, inventory, customer_id="web-01234567890123456789012345678901",
        product_id="prod-101", quantity=2,
        customer_name="Kiran", customer_phone="9876543210",
        shipping_address="12 Garden Lane", postal_code="560001",
    )
    order_id = order_dict["order_id"]
    order = db.query(OrderORM).filter_by(order_id=order_id).one()
    assert order.status == "awaiting_payment"
    assert inventory.get_stock("prod-101").quantity == initial_stock - 2

    # Create customer conversation so they get the expiry message
    conv = ConversationORM(
        customer_id=order.customer_id, channel="website", state={},
    )
    db.add(conv)
    db.commit()

    # Move order creation timestamp 30 minutes in the past
    past_time = utcnow() - timedelta(minutes=30)
    order.created_at = past_time
    db.commit()

    # Run expire_unpaid_orders with 15 min TTL
    expired_count = expire_unpaid_orders(db, now=utcnow(), ttl_minutes=15)
    assert expired_count == 1

    db.refresh(order)
    assert order.status == "cancelled"
    assert order.stock_restored is True

    # Stock is fully restored in inventory
    restored_stock = inventory.get_stock("prod-101").quantity
    assert restored_stock == initial_stock

    # Inventory audit entry exists
    audit = db.query(InventoryAuditORM).filter_by(product_id="prod-101").order_by(InventoryAuditORM.id.desc()).first()
    assert audit is not None
    assert "restored:2" in audit.new_value

    # Customer message was dispatched
    outbox = db.query(WebhookOutboxORM).filter(
        WebhookOutboxORM.event_key.like(f"order-status:{order.order_id}:expired%"),
    ).first()
    assert outbox is not None
    assert "expired" in outbox.payload

    # Second pass: already expired, returns 0
    second_pass = expire_unpaid_orders(db, now=utcnow(), ttl_minutes=15)
    assert second_pass == 0
    # Stock does NOT increase again
    assert inventory.get_stock("prod-101").quantity == initial_stock


# ---------------------------------------------------------------------------
# 7. Out-of-stock race condition prevention
# ---------------------------------------------------------------------------

def test_out_of_stock_race_condition(tmp_path):
    db_path = tmp_path / "race.sqlite"
    test_engine = create_engine(f"sqlite:///{db_path}", connect_args={"timeout": 15})
    Base.metadata.create_all(test_engine)
    sessions = sessionmaker(bind=test_engine, expire_on_commit=False)
    with sessions() as db:
        seed_database(db_session=db)
        item = db.query(InventoryItemORM).filter_by(product_id="prod-101").one()
        item.quantity = 1
        db.commit()

    inv = SQLiteInventoryService(session_factory=sessions)
    results = []
    errors = []

    def try_place_order(worker_id):
        with sessions() as local_db:
            try:
                ord_res = place_order_record(
                    local_db, inv, customer_id=f"web-worker-{worker_id}-01234567890123456789",
                    product_id="prod-101", quantity=1, customer_name=f"Worker {worker_id}",
                    customer_phone="9876543210", shipping_address="12 Race Track Road", postal_code="560001",
                )
                results.append(ord_res)
            except HTTPException as exc:
                errors.append(exc)

    t1 = threading.Thread(target=try_place_order, args=(1,))
    t2 = threading.Thread(target=try_place_order, args=(2,))

    t1.start()
    t2.start()
    t1.join()
    t2.join()

    test_engine.dispose()

    # Exactly 1 thread must succeed, and 1 must fail with 409 Conflict
    assert len(results) == 1
    assert len(errors) == 1
    assert errors[0].status_code == 409
    assert inv.get_stock("prod-101").quantity == 0


# ---------------------------------------------------------------------------
# 8. Customer status messages lifecycle (paid, shipped, tracking, expired)
# ---------------------------------------------------------------------------

def test_customer_status_messages_lifecycle(clean_db, monkeypatch):
    db, inventory, _ = clean_db

    # Setup customer order
    order = OrderORM(
        order_id="SP-STATUS-TEST-1", tenant_id="default",
        customer_id="web-01234567890123456789012345678901",
        customer_name="Priya", customer_phone="9876543210",
        product_id="prod-101", product_name="Solstice Ring", quantity=1, unit_price=2000,
        status="pending_payment", stock_restored=False, created_at=utcnow(),
        payment_url="https://rzp.io/i/test",
    )
    db.add(order)
    conv = ConversationORM(
        customer_id=order.customer_id, channel="website",
        state={"active_order_id": order.order_id},
    )
    db.add(conv)
    db.commit()

    # 1. Message: paid
    msg_paid = send_customer_order_status_message(db, order, "paid")
    assert "Payment confirmed!" in msg_paid
    assert order.order_id in msg_paid

    # 2. Message: shipped
    order.courier_name = "BlueDart"
    order.awb_code = "BLUEDART-888"
    order.tracking_url = "https://track.bluedart.example/888"
    order.status = "courier_assigned"
    msg_shipped = send_customer_order_status_message(db, order, "shipped")
    assert "shipped via BlueDart" in msg_shipped
    assert "BLUEDART-888" in msg_shipped
    assert "https://track.bluedart.example/888" in msg_shipped

    # 3. Message: expired
    msg_expired = send_customer_order_status_message(db, order, "expired")
    assert "reservation for order SP-STATUS-TEST-1 (Solstice Ring) has expired" in msg_expired

    # Verify tracking status query in chat
    fake_app = MagicMock()
    fake_app.state = MagicMock()
    fake_app.state.inventory_service = inventory
    req = Request({
        "type": "http", "http_version": "1.1", "method": "POST", "scheme": "https",
        "path": "/webhook/message", "raw_path": b"/webhook/message", "query_string": b"",
        "headers": [], "server": ("test", 443), "client": ("127.0.0.1", 1234), "app": fake_app,
    })
    msg_track = IncomingMessage(
        message_id="msg-track-1", customer_id=order.customer_id,
        channel="website", text="Where is order SP-STATUS-TEST-1?", timestamp=utcnow(),
    )
    track_resp = process_incoming_message(msg_track, req, db)
    assert track_resp["action"]["intent"] == Intent.shipping_query
    assert "SP-STATUS-TEST-1" in track_resp["action"]["response_text"]


# ---------------------------------------------------------------------------
# 9. Auth and per-tenant rate limits on order endpoints
# ---------------------------------------------------------------------------

def test_order_endpoints_auth_and_rate_limits(clean_db):
    db, inventory, _ = clean_db

    dummy_req = Request({
        "type": "http", "http_version": "1.1", "method": "POST", "scheme": "https",
        "path": "/orders", "raw_path": b"/orders", "query_string": b"",
        "headers": [], "server": ("test", 443), "client": ("127.0.0.1", 1234),
    })

    # Test seller auth on seller endpoints
    from core.security import require_seller_access
    with pytest.raises(HTTPException) as exc:
        require_seller_access(dummy_req, authorization=None, db=db)
    assert exc.value.status_code in (401, 503)

    with pytest.raises(HTTPException) as exc:
        require_seller_access(dummy_req, authorization="Bearer invalid-token", db=db)
    assert exc.value.status_code in (401, 403, 503)

    # list_orders with valid session
    orders_list = list_orders(customer_id=None, limit=10, offset=0, _seller=None, db=db)
    assert isinstance(orders_list, list)

    # Test per-tenant rate limit key generation
    t_token = current_tenant_id.set("tenant_alpha")
    try:
        rate_key = get_tenant_rate_key(dummy_req)
        assert rate_key == "tenant:tenant_alpha"

        current_tenant_id.set("tenant_beta")
        rate_key_beta = get_tenant_rate_key(dummy_req)
        assert rate_key_beta == "tenant:tenant_beta"
    finally:
        current_tenant_id.reset(t_token)


def test_the_session_is_clean_before_stock_is_reserved(clean_db, monkeypatch):
    """A live Telegram order died here with "database is locked" at the final step.

    InventoryService reserves stock on a session of its own. While the request session
    still held uncommitted writes - the customer's own message - that second connection
    could not take SQLite's write lock, waited out the busy timeout and failed, so the
    order was never created and the customer got no reply at all.
    """
    import api.routes_chat as routes_chat

    db, inventory, _ = clean_db
    monkeypatch.setattr("api.routes_chat.tenant_setting", lambda k: None)
    monkeypatch.setattr("api.routes_orders.tenant_setting", lambda k: None)

    state = {
        "active_product_id": "prod-101",
        "quantity": 1,
        "pending_question": None,
        "checkout_step": "ready_to_create_order",
        "checkout_name": "Aditi Roy",
        "checkout_phone": "9876543210",
        "checkout_address": "Flat 402, Sunshine Apts, Indiranagar, Bengaluru",
        "checkout_pin": "560038",
    }
    conv = ConversationORM(
        customer_id="web-09876543210987654321098765432109",
        channel="website",
        state=state,
    )
    db.add(conv)
    db.commit()

    action = AgentAction(
        agent="commerce",
        intent=Intent.order_request,
        response_text="Placing your order now.",
        product_id="prod-101",
        quantity=1,
        confidence=1.0,
        conversation_state=state,
    )

    fake_app = MagicMock()
    fake_app.state.inventory_service = inventory
    fake_app.state.orchestrator.process_event = MagicMock(return_value=action)
    req = Request({
        "type": "http", "http_version": "1.1", "method": "POST", "scheme": "https",
        "path": "/webhook/message", "raw_path": b"/webhook/message", "query_string": b"",
        "headers": [], "server": ("test", 443), "client": ("127.0.0.1", 1234), "app": fake_app,
    })

    seen: dict[str, Any] = {}
    original = routes_chat.place_order_record

    def _spy(session, inventory_service, **kwargs):
        # Not session.new: autoflush empties that while the write lock is still held.
        # An open transaction here is what blocks the inventory service's connection.
        seen["in_transaction"] = session.in_transaction()
        return original(session, inventory_service, **kwargs)

    monkeypatch.setattr("api.routes_chat.place_order_record", _spy)

    message = IncomingMessage(
        message_id="msg-lock-1",
        customer_id="web-09876543210987654321098765432109",
        channel="website",
        text="560038",
        timestamp=utcnow(),
    )
    result = process_incoming_message(message, req, db)

    assert seen["in_transaction"] is False, (
        "the request session must hold no open write transaction when the inventory "
        "service reserves stock on its own connection"
    )
    assert result["action"]["order_id"]
