"""Order persistence, delivery data, and inventory reservation checks."""
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from agents.inventory.service import SQLiteInventoryService
from api.routes_orders import place_order_record
from db.base import Base
from db.conversation_models import OrderORM
import db.conversation_models  # noqa: F401
import db.inventory_models  # noqa: F401
from scripts.seed_db import seed_database


@pytest.fixture
def order_context():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    db = sessions()
    seed_database(db_session=db)
    yield db, SQLiteInventoryService(session_factory=sessions)
    db.close()
    Base.metadata.drop_all(engine)


def details():
    return {"customer_name": "Asha Rao", "customer_phone": "9876543210",
            "shipping_address": "10 Garden Lane, Jaipur", "postal_code": "302001"}


def test_order_persists_and_reserves_stock(order_context):
    db, inventory = order_context
    order = place_order_record(db, inventory, customer_id="customer-1", product_id="prod-101", quantity=2, **details())
    assert order["order_id"].startswith("SP-")
    assert order["status"] == "awaiting_payment"
    assert order["total"] == 2900
    assert order["postal_code"] == "302001"
    assert inventory.get_stock("prod-101").quantity == 6
    assert db.query(OrderORM).count() == 1


def test_missing_delivery_details_does_not_reserve_stock(order_context):
    db, inventory = order_context
    with pytest.raises(HTTPException) as error:
        place_order_record(db, inventory, customer_id="customer-1", product_id="prod-101", quantity=1)
    assert error.value.status_code == 422
    assert inventory.get_stock("prod-101").quantity == 8
    assert db.query(OrderORM).count() == 0


def test_oversell_does_not_create_an_order(order_context):
    db, inventory = order_context
    with pytest.raises(HTTPException) as error:
        place_order_record(db, inventory, customer_id="customer-1", product_id="prod-101", quantity=9, **details())
    assert error.value.status_code == 409
    assert inventory.get_stock("prod-101").quantity == 8
    assert db.query(OrderORM).count() == 0


def test_paid_order_fulfillment_label_retry_pickup_and_tracking(order_context, monkeypatch):
    from api.routes_orders import (FulfillmentPayload, create_fulfillment, retry_order_label,
                                   schedule_shipment_pickup, track_shipment, list_orders)
    from core.shipping import ShippingProviderError

    db, _ = order_context
    order = OrderORM(order_id="SP-TEST-FULFILL", customer_id="customer-fulfill",
        customer_name="Asha Rao", customer_phone="9876543210", customer_email="asha@example.test",
        shipping_address="10 Garden Lane", shipping_city="Jaipur", shipping_state="Rajasthan",
        postal_code="302001", product_id="prod-101", product_name="Moonstone ring", quantity=1,
        unit_price=1450, status="paid")
    db.add(order)
    db.commit()
    monkeypatch.setattr("api.routes_orders.shiprocket.create_order", lambda **kwargs: {
        "shipment_id": 987, "tracking_url": "https://track.test/987"})
    monkeypatch.setattr("api.routes_orders.shiprocket.assign_awb", lambda shipment_id: {
        "awb_code": "AWB-987", "courier_name": "TestCourier"})
    label_calls = []
    def label(shipment_id):
        label_calls.append(shipment_id)
        if len(label_calls) == 1:
            raise ShippingProviderError("temporary label outage")
        return "https://label.test/987"
    monkeypatch.setattr("api.routes_orders.shiprocket.generate_label", label)
    monkeypatch.setattr("api.routes_orders.shiprocket.schedule_pickup", lambda shipment_id: {"ok": True})
    monkeypatch.setattr("api.routes_orders.shiprocket.track_awb", lambda awb: {"status": "in transit"})

    payload = FulfillmentPayload(package_length_cm=10, package_breadth_cm=10,
                                 package_height_cm=5, package_weight_kg=0.3)
    created = create_fulfillment("SP-TEST-FULFILL", payload, None, db)
    assert created["tracking_url"] == "https://track.test/987"
    assert created["awb_code"] == "AWB-987" and created["label_url"] is None
    labelled = retry_order_label("SP-TEST-FULFILL", None, db)
    assert labelled["label_url"] == "https://label.test/987"
    picked = schedule_shipment_pickup("SP-TEST-FULFILL", None, db)
    assert picked["status"] == "pickup_scheduled"
    assert track_shipment("SP-TEST-FULFILL", None, db)["tracking"]["status"] == "in transit"
    assert len(list_orders(None, 50, 0, None, db)) == 1


def test_fulfillment_and_label_endpoints_fail_closed(order_context):
    from api.routes_orders import FulfillmentPayload, create_fulfillment, retry_order_label

    db, _ = order_context
    payload = FulfillmentPayload(package_length_cm=10, package_breadth_cm=10,
                                 package_height_cm=10, package_weight_kg=1)
    with pytest.raises(HTTPException) as error:
        create_fulfillment("does-not-exist", payload, None, db)
    assert error.value.status_code == 404
    order = OrderORM(order_id="SP-TEST-UNPAID", customer_id="customer", product_id="prod-101",
        product_name="Ring", quantity=1, unit_price=10, status="awaiting_payment")
    db.add(order)
    db.commit()
    with pytest.raises(HTTPException) as error:
        create_fulfillment(order.order_id, payload, None, db)
    assert error.value.status_code == 409
    with pytest.raises(HTTPException) as error:
        retry_order_label(order.order_id, None, db)
    assert error.value.status_code == 409


def test_place_order_record_idempotency_and_product_not_found(order_context):
    db, inventory = order_context
    # 1. Product not found
    with pytest.raises(HTTPException) as exc:
        place_order_record(db, inventory, customer_id="c1", product_id="non-existent", quantity=1, **details())
    assert exc.value.status_code == 404

    # 2. Idempotency hit
    order1 = place_order_record(db, inventory, customer_id="c1", product_id="prod-101", quantity=1, idempotency_key="idemp-orders-test", **details())
    order2 = place_order_record(db, inventory, customer_id="c1", product_id="prod-101", quantity=1, idempotency_key="idemp-orders-test", **details())
    assert order1["order_id"] == order2["order_id"]


def test_place_dm_order_record(order_context, monkeypatch):
    from api.routes_orders import place_dm_order_record
    db, inventory = order_context

    monkeypatch.setattr("api.routes_orders.razorpay_gateway.create_payment_link",
                        lambda **kwargs: {"id": "plink_dm_123", "short_url": "https://rzp.io/i/dm123"})

    # Missing product
    with pytest.raises(HTTPException) as exc:
        place_dm_order_record(db, inventory, customer_id="c1", product_id="prod-missing", quantity=1)
    assert exc.value.status_code == 404

    # Oversell
    with pytest.raises(HTTPException) as exc:
        place_dm_order_record(db, inventory, customer_id="c1", product_id="prod-101", quantity=999)
    assert exc.value.status_code == 409

    # Successful DM order
    dm_order = place_dm_order_record(db, inventory, customer_id="c1", product_id="prod-101", quantity=1, customer_phone="9876543210")
    assert dm_order["status"] == "pending_payment"
    assert dm_order["order_id"].startswith("SP-")


def test_fulfillment_error_branches(order_context, monkeypatch):
    from api.routes_orders import FulfillmentPayload, create_fulfillment
    from core.shipping import ShippingProviderError

    db, _ = order_context
    payload = FulfillmentPayload(package_length_cm=10, package_breadth_cm=10,
                                 package_height_cm=5, package_weight_kg=0.3)

    # Missing email / city / state
    order = OrderORM(order_id="SP-MISSING-FIELDS", customer_id="c1", product_id="prod-101",
                     product_name="Ring", quantity=1, unit_price=1000, status="paid")
    db.add(order)
    db.commit()
    with pytest.raises(HTTPException) as exc:
        create_fulfillment(order.order_id, payload, None, db)
    assert exc.value.status_code == 422
    assert "delivery city" in exc.value.detail

    # Add missing details
    order.customer_email = "test@example.com"
    order.shipping_city = "Bengaluru"
    order.shipping_state = "Karnataka"
    db.commit()

    # Shiprocket create_order failure
    def fail_create(**kw):
        raise ShippingProviderError("Shiprocket down")
    monkeypatch.setattr("api.routes_orders.shiprocket.create_order", fail_create)
    with pytest.raises(HTTPException) as exc:
        create_fulfillment(order.order_id, payload, None, db)
    assert exc.value.status_code == 502

    # Shiprocket assign_awb failure
    monkeypatch.setattr("api.routes_orders.shiprocket.create_order",
                        lambda **kw: {"shipment_id": "ship-555", "tracking_url": "https://track/555"})
    def fail_assign(*args, **kw):
        raise ShippingProviderError("Courier assignment failed")
    monkeypatch.setattr("api.routes_orders.shiprocket.assign_awb", fail_assign)
    with pytest.raises(HTTPException) as exc:
        create_fulfillment(order.order_id, payload, None, db)
    assert exc.value.status_code == 502


def test_retry_label_and_pickup_and_tracking_more_branches(order_context, monkeypatch):
    from api.routes_orders import retry_order_label, schedule_shipment_pickup, track_shipment
    from core.shipping import ShippingProviderError
    db, _ = order_context

    # Label on order with missing awb
    order = OrderORM(order_id="SP-NO-AWB", customer_id="c1", product_id="prod-101",
                     product_name="Ring", quantity=1, unit_price=1000, status="paid",
                     shipment_id="ship-1")
    db.add(order)
    db.commit()
    with pytest.raises(HTTPException) as exc:
        retry_order_label(order.order_id, None, db)
    assert exc.value.status_code == 409

    # Label already present
    order.awb_code = "AWB-1"
    order.label_url = "https://label/1"
    db.commit()
    res = retry_order_label(order.order_id, None, db)
    assert res["label_url"] == "https://label/1"

    # Label generation provider error
    order.label_url = None
    db.commit()
    def fail_label(sid):
        raise ShippingProviderError("label error")
    monkeypatch.setattr("api.routes_orders.shiprocket.generate_label", fail_label)
    with pytest.raises(HTTPException) as exc:
        retry_order_label(order.order_id, None, db)
    assert exc.value.status_code == 502

    # Pickup missing shipment
    with pytest.raises(HTTPException) as exc:
        schedule_shipment_pickup("SP-NO-SUCH-ORDER", None, db)
    assert exc.value.status_code == 404

    # Pickup already scheduled
    order.status = "pickup_scheduled"
    db.commit()
    res = schedule_shipment_pickup(order.order_id, None, db)
    assert res["status"] == "pickup_scheduled"

    # Pickup provider error
    order.status = "courier_assigned"
    db.commit()
    def fail_pickup(sid):
        raise ShippingProviderError("pickup error")
    monkeypatch.setattr("api.routes_orders.shiprocket.schedule_pickup", fail_pickup)
    with pytest.raises(HTTPException) as exc:
        schedule_shipment_pickup(order.order_id, None, db)
    assert exc.value.status_code == 502

    # Track shipment missing awb
    order.awb_code = None
    db.commit()
    with pytest.raises(HTTPException) as exc:
        track_shipment(order.order_id, None, db)
    assert exc.value.status_code == 404

    # Track shipment provider error
    order.awb_code = "AWB-1"
    db.commit()
    def fail_track(awb):
        raise ShippingProviderError("track error")
    monkeypatch.setattr("api.routes_orders.shiprocket.track_awb", fail_track)
    with pytest.raises(HTTPException) as exc:
        track_shipment(order.order_id, None, db)
    assert exc.value.status_code == 502


def test_verify_payment_endpoint(order_context, monkeypatch):
    from api.routes_orders import verify_payment, PaymentVerificationPayload
    from core.payments import PaymentProviderError
    db, _ = order_context

    order = OrderORM(order_id="SP-VERIFY-1", customer_id="c1", product_id="prod-101",
                     product_name="Ring", quantity=1, unit_price=1000,
                     status="pending_payment", razorpay_order_id="order_rzp_999")
    db.add(order)
    db.commit()

    payload = PaymentVerificationPayload(
        razorpay_order_id="order_rzp_999",
        razorpay_payment_id="pay_999",
        razorpay_signature="sig_999"
    )

    # 1. Order not found / mismatch
    with pytest.raises(HTTPException) as exc:
        verify_payment("SP-NONEXISTENT", payload, db=db)
    assert exc.value.status_code == 404

    # 2. Signature verification failed
    monkeypatch.setattr("api.routes_orders.razorpay_gateway.verify_checkout_signature", lambda o, p, s: False)
    with pytest.raises(HTTPException) as exc:
        verify_payment(order.order_id, payload, db=db)
    assert exc.value.status_code == 400

    # 3. Fetch payment provider error
    monkeypatch.setattr("api.routes_orders.razorpay_gateway.verify_checkout_signature", lambda o, p, s: True)
    def fail_fetch(pid):
        raise PaymentProviderError("Fetch failed")
    monkeypatch.setattr("api.routes_orders.razorpay_gateway.fetch_payment", fail_fetch)
    with pytest.raises(HTTPException) as exc:
        verify_payment(order.order_id, payload, db=db)
    assert exc.value.status_code == 502

    # 4. Payment not captured
    monkeypatch.setattr("api.routes_orders.razorpay_gateway.fetch_payment",
                        lambda pid: {"order_id": "order_rzp_999", "status": "authorized"})
    with pytest.raises(HTTPException) as exc:
        verify_payment(order.order_id, payload, db=db)
    assert exc.value.status_code == 409

    # 5. Success
    monkeypatch.setattr("api.routes_orders.razorpay_gateway.fetch_payment",
                        lambda pid: {"order_id": "order_rzp_999", "status": "captured"})
    res = verify_payment(order.order_id, payload, db=db)
    assert res["status"] == "paid"
    assert res["razorpay_payment_id"] == "pay_999"


@pytest.mark.asyncio
async def test_razorpay_webhook_edge_cases(order_context, monkeypatch):
    import json
    from api.routes_orders import razorpay_webhook
    from starlette.requests import Request
    db, inventory = order_context

    order = OrderORM(order_id="SP-WH-EDGE", customer_id="c1", product_id="prod-101",
                     product_name="Ring", quantity=1, unit_price=1000,
                     status="pending_payment", razorpay_order_id="order_edge_123")
    db.add(order)
    db.commit()

    def make_req(body_bytes: bytes):
        async def receive():
            return {"type": "http.request", "body": body_bytes}
        return Request({"type": "http", "method": "POST", "headers": []}, receive=receive)

    # 1. Payload > 1MB
    large_req = make_req(b"x" * (1024 * 1024 + 10))
    with pytest.raises(HTTPException) as exc:
        await razorpay_webhook(large_req, signature="sig", event_id="evt-1", db=db)
    assert exc.value.status_code == 413

    # 2. Invalid signature
    monkeypatch.setattr("api.routes_orders.razorpay_gateway.verify_webhook_signature", lambda b, s: False)
    small_req = make_req(b"{}")
    with pytest.raises(HTTPException) as exc:
        await razorpay_webhook(small_req, signature="sig", event_id="evt-2", db=db)
    assert exc.value.status_code == 401
    monkeypatch.setattr("api.routes_orders.razorpay_gateway.verify_webhook_signature", lambda b, s: True)

    # 3. Missing event_id
    with pytest.raises(HTTPException) as exc:
        await razorpay_webhook(small_req, signature="sig", event_id=None, db=db)
    assert exc.value.status_code == 400

    # 4. Invalid JSON
    bad_json_req = make_req(b"{invalid-json")
    with pytest.raises(HTTPException) as exc:
        await razorpay_webhook(bad_json_req, signature="sig", event_id="evt-3", db=db)
    assert exc.value.status_code == 400

    # 5. Ignored event type (e.g. refund.created)
    ignored_req = make_req(json.dumps({"event": "refund.created", "payload": {}}).encode())
    res_ign = await razorpay_webhook(ignored_req, signature="sig", event_id="evt-ignored", db=db)
    assert res_ign["status"] == "ignored"

    # 6. Malformed payload
    malformed_req = make_req(json.dumps({"event": "payment.captured", "payload": {}}).encode())
    with pytest.raises(HTTPException) as exc:
        await razorpay_webhook(malformed_req, signature="sig", event_id="evt-malformed", db=db)
    assert exc.value.status_code == 400

    # 7. Order not found
    unknown_order_req = make_req(json.dumps({
        "event": "payment.captured",
        "payload": {"payment": {"entity": {"order_id": "order_unknown", "amount": 100000, "currency": "INR", "id": "pay_unk"}}}
    }).encode())
    res_unk = await razorpay_webhook(unknown_order_req, signature="sig", event_id="evt-unk-ord", db=db)
    assert res_unk["status"] == "ignored"

    # 8. Amount mismatch
    mismatch_req = make_req(json.dumps({
        "event": "payment.captured",
        "payload": {"payment": {"entity": {"order_id": "order_edge_123", "amount": 50000, "currency": "INR", "id": "pay_mismatch"}}}
    }).encode())
    with pytest.raises(HTTPException) as exc:
        await razorpay_webhook(mismatch_req, signature="sig", event_id="evt-mismatch", db=db)
    assert exc.value.status_code == 400

    # 9. Payment arrived after stock reservation expired (late payment)
    order.stock_restored = True
    order.status = "cancelled"
    db.commit()
    late_req = make_req(json.dumps({
        "event": "payment.captured",
        "payload": {"payment": {"entity": {"order_id": "order_edge_123", "amount": 100000, "currency": "INR", "id": "pay_late"}}}
    }).encode())
    res_late = await razorpay_webhook(late_req, signature="sig", event_id="evt-late", db=db)
    assert res_late["status"] == "processed"
    db.refresh(order)
    assert order.status == "payment_review"

    # 10. Payment failed event restores stock
    order_fail = OrderORM(order_id="SP-WH-FAIL", customer_id="c1", product_id="prod-101",
                          product_name="Ring", quantity=1, unit_price=1000,
                          status="pending_payment", razorpay_order_id="order_fail_123")
    db.add(order_fail)
    db.commit()
    fail_req = make_req(json.dumps({
        "event": "payment.failed",
        "payload": {"payment": {"entity": {"order_id": "order_fail_123", "amount": 100000, "currency": "INR", "id": "pay_fail"}}}
    }).encode())
    res_fail = await razorpay_webhook(fail_req, signature="sig", event_id="evt-fail-1", db=db)
    assert res_fail["status"] == "processed"
    db.refresh(order_fail)
    assert order_fail.status == "payment_failed"
    assert order_fail.stock_restored is True


def test_list_orders_filtering_by_customer_id(order_context):
    from api.routes_orders import list_orders
    db, _ = order_context
    orders = list_orders(customer_id="customer-1", limit=10, offset=0, _seller=None, db=db)
    assert isinstance(orders, list)


def test_create_order_prod_checks_and_payment_failure(order_context, monkeypatch):
    from api.routes_orders import create_order, PlaceOrderPayload, FulfillmentPayload, create_fulfillment
    from core.payments import PaymentProviderError
    from core.config import settings
    from starlette.requests import Request
    db, inventory = order_context

    payload = PlaceOrderPayload(
        customer_id="web-01234567890123456789012345678901", product_id="prod-101", quantity=1,
        customer_name="Name", customer_phone="9876543210",
        shipping_address="Address 12345", postal_code="560001"
    )

    req = Request({
        "type": "http", "http_version": "1.1", "method": "POST", "scheme": "https",
        "path": "/orders", "raw_path": b"/orders", "query_string": b"",
        "headers": [(b"idempotency-key", b"test-key-hdr")], "server": ("test", 443), "client": ("127.0.0.1", 1234),
    })

    # 1. Production check without razorpay / webhook secret
    orig_env = settings.APP_ENV
    try:
        settings.APP_ENV = "production"
        monkeypatch.setattr("core.payments.RazorpayGateway.configured", property(lambda self: False))
        with pytest.raises(HTTPException) as exc:
            create_order(payload, req, db=db, inventory=inventory)
        assert exc.value.status_code == 503
    finally:
        settings.APP_ENV = orig_env

    # 2. Razorpay create_order fails with PaymentProviderError
    monkeypatch.setattr("core.payments.RazorpayGateway.configured", property(lambda self: True))
    def fail_create_rzp(**kw):
        raise PaymentProviderError("RZP create failed")
    monkeypatch.setattr("api.routes_orders.razorpay_gateway.create_order", fail_create_rzp)
    with pytest.raises(HTTPException) as exc:
        create_order(payload, req, db=db, inventory=inventory)
    assert exc.value.status_code == 502

    # 3. Create fulfillment on order with awb_code already returns existing
    order_awb = OrderORM(order_id="SP-ALREADY-AWB", customer_id="c1", product_id="prod-101",
                         product_name="Ring", quantity=1, unit_price=1000, status="paid",
                         awb_code="AWB-ALREADY")
    db.add(order_awb)
    db.commit()
    fpayload = FulfillmentPayload(package_length_cm=10, package_breadth_cm=10,
                                  package_height_cm=5, package_weight_kg=0.3)
    res_awb = create_fulfillment("SP-ALREADY-AWB", fpayload, None, db=db)
    assert res_awb["awb_code"] == "AWB-ALREADY"


@pytest.mark.asyncio
async def test_order_expiry_scheduler_single_pass(order_context, monkeypatch):
    import asyncio
    from api.routes_orders import order_expiry_scheduler
    ran = False
    def mock_expire(db):
        nonlocal ran
        ran = True

    monkeypatch.setattr("api.routes_orders.expire_unpaid_orders", mock_expire)

    async def cancel_sleep(secs):
        raise asyncio.CancelledError()
    monkeypatch.setattr(asyncio, "sleep", cancel_sleep)

    try:
        await order_expiry_scheduler()
    except asyncio.CancelledError:
        pass
    assert ran is True


@pytest.mark.asyncio
async def test_razorpay_webhook_link_id_query_and_non_dict(order_context, monkeypatch):
    import json
    from api.routes_orders import razorpay_webhook
    from starlette.requests import Request
    db, _ = order_context

    order = OrderORM(order_id="SP-WH-LINK", customer_id="c1", product_id="prod-101",
                     product_name="Ring", quantity=1, unit_price=1000,
                     status="pending_payment", razorpay_payment_link_id="plink_matched_123")
    db.add(order)
    db.commit()

    monkeypatch.setattr("api.routes_orders.razorpay_gateway.verify_webhook_signature", lambda b, s: True)

    def make_req(body_bytes: bytes):
        async def receive():
            return {"type": "http.request", "body": body_bytes}
        return Request({"type": "http", "method": "POST", "headers": []}, receive=receive)

    # 1. Non-dict JSON payload
    req_non_dict = make_req(b'"just a string"')
    with pytest.raises(HTTPException) as exc:
        await razorpay_webhook(req_non_dict, signature="sig", event_id="evt-str", db=db)
    assert exc.value.status_code == 400

    # 2. Payment captured with payment_link_id lookup
    req_link = make_req(json.dumps({
        "event": "payment.captured",
        "payload": {"payment": {"entity": {"payment_link_id": "plink_matched_123", "amount": 100000, "currency": "INR", "id": "pay_link_ok"}}}
    }).encode())
    res = await razorpay_webhook(req_link, signature="sig", event_id="evt-link-ok", db=db)
    assert res["status"] == "processed"
    db.refresh(order)
    assert order.status == "paid"


def test_order_placement_with_variant_and_restoration(order_context):
    from api.routes_orders import restore_unpaid_order_stock
    from db.inventory_models import ProductVariantORM
    db, inventory = order_context

    variants = inventory.find_variants("prod-101")
    assert len(variants) > 0
    target_var = variants[0]
    initial_var_qty = target_var.quantity
    initial_total_stock = inventory.get_stock("prod-101").quantity

    order_dict = place_order_record(
        db, inventory, customer_id="customer-variant-1",
        product_id="prod-101", quantity=1, variant_id=target_var.id,
        **details(),
    )
    assert order_dict["variant_id"] == target_var.id
    assert order_dict["quantity"] == 1

    v_after = db.query(ProductVariantORM).filter_by(id=target_var.id).first()
    assert v_after.quantity == initial_var_qty - 1
    assert inventory.get_stock("prod-101").quantity == initial_total_stock - 1

    order_orm = db.query(OrderORM).filter_by(order_id=order_dict["order_id"]).first()
    restored = restore_unpaid_order_stock(db, order_orm, "cancelled")
    assert restored is True

    db.refresh(v_after)
    assert v_after.quantity == initial_var_qty
    assert inventory.get_stock("prod-101").quantity == initial_total_stock
