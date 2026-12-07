"""Order placement and order lookup for the SellerPilot storefront."""

from core.time import utcnow
from db.pii import customer_lookup_hash
from db.tenant_scope import current_tenant_id
from secrets import token_hex
from datetime import timedelta
import json
import logging
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from api.routes_inventory import get_inventory_service
from core.interfaces import InventoryService
from db.base import get_db
from db.conversation_models import ConversationORM, MessageORM, OrderORM
from db.inventory_models import InventoryAuditORM, InventoryItemORM, ProductVariantORM
from db.security_models import RazorpayEventORM
from db.agent_models import WebhookOutboxORM
from db.base import SessionLocal
from core.security import require_seller_access
from core.config import settings
from core.payments import PaymentProviderError, razorpay_gateway
from core.shipping import ShippingProviderError, shiprocket
from core.tenants import tenant_setting
from core.rate_limit import get_session_rate_key, get_tenant_rate_key, limiter

router = APIRouter(prefix="/orders", tags=["orders"])
webhook_router = APIRouter(prefix="/webhooks", tags=["webhooks"])
logger = logging.getLogger(__name__)


class PlaceOrderPayload(BaseModel):
    product_id: str = Field(min_length=1, max_length=64)
    variant_id: str | None = Field(default=None, max_length=128)
    quantity: int = Field(default=1, ge=1, le=10)
    customer_id: str = Field(min_length=36, max_length=64, pattern=r"^web-[A-Za-z0-9_-]{32,60}$")
    customer_name: str = Field(min_length=1, max_length=128)
    customer_phone: str = Field(min_length=8, max_length=32)
    shipping_address: str = Field(min_length=8, max_length=1000)
    postal_code: str = Field(pattern=r"^[1-9][0-9]{5}$", description="Six-digit Indian PIN code")
    customer_email: str | None = Field(default=None, max_length=255)
    shipping_city: str | None = Field(default=None, max_length=128)
    shipping_state: str | None = Field(default=None, max_length=128)


class FulfillmentPayload(BaseModel):
    package_length_cm: float = Field(gt=0, le=200)
    package_breadth_cm: float = Field(gt=0, le=200)
    package_height_cm: float = Field(gt=0, le=200)
    package_weight_kg: float = Field(gt=0, le=50)


class PaymentVerificationPayload(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


def place_order_record(
    db: Session,
    inventory: InventoryService,
    *,
    customer_id: str,
    product_id: str,
    quantity: int,
    variant_id: str | None = None,
    customer_name: str | None = None,
    customer_phone: str | None = None,
    shipping_address: str | None = None,
    postal_code: str | None = None,
    customer_email: str | None = None,
    shipping_city: str | None = None,
    shipping_state: str | None = None,
    idempotency_key: str | None = None,
) -> dict:
    if idempotency_key:
        existing = db.query(OrderORM).filter(OrderORM.idempotency_key == idempotency_key).first()
        if existing:
            return order_payload(existing)
    if not customer_name or not customer_phone or not shipping_address or not postal_code:
        raise HTTPException(
            status_code=422,
            detail="To finish checkout, provide your name, phone number, delivery address, and six-digit PIN code.",
        )
    product = next((p for p in inventory.find_products(product_id) if p.id == product_id), None)
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found.")
    stock = inventory.get_stock(product_id, variant_id=variant_id)
    if stock is None or not stock.in_stock or stock.quantity < quantity:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Not enough stock to place this order.",
                "available": stock.quantity if stock else 0,
            },
        )
    if not inventory.reserve(product_id, quantity, variant_id=variant_id):
        raise HTTPException(
            status_code=409,
            detail="Stock changed before the order could be placed. Please try again.",
        )

    unit_price = product.price
    if variant_id:
        try:
            variants = inventory.find_variants(product_id)
            matched_v = next(
                (v for v in variants if v.id == variant_id or v.external_variant_id == variant_id),
                None,
            )
            if matched_v:
                unit_price = matched_v.price
        except Exception:
            pass

    order = OrderORM(
        order_id=f"SP-{utcnow():%y%m%d}-{token_hex(3).upper()}",
        idempotency_key=idempotency_key,
        customer_id=customer_id,
        customer_name=customer_name,
        customer_phone=customer_phone,
        shipping_address=shipping_address,
        postal_code=postal_code,
        customer_email=customer_email,
        shipping_city=shipping_city,
        shipping_state=shipping_state,
        product_id=product.id,
        variant_id=variant_id,
        product_name=product.name,
        quantity=quantity,
        unit_price=unit_price,
        status="awaiting_payment",
        created_at=utcnow(),
    )
    try:
        db.add(order)
        db.commit()
        db.refresh(order)
    except Exception:
        db.rollback()
        try:
            inventory.adjust_stock(
                product_id, quantity, "Order persistence compensation", variant_id=variant_id
            )
        except Exception:
            pass
        raise
    return order_payload(order)


def place_dm_order_record(
    db: Session,
    inventory: InventoryService,
    *,
    customer_id: str,
    product_id: str,
    quantity: int,
    customer_phone: str | None = None,
    variant_id: str | None = None,
) -> dict:
    """Reserve a product from an explicit DM order and create a payable order."""
    product = next(
        (item for item in inventory.find_products(product_id) if item.id == product_id), None
    )
    stock = inventory.get_stock(product_id, variant_id=variant_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found.")
    if not stock or not stock.in_stock or stock.quantity < quantity:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Not enough stock to place this order.",
                "available": stock.quantity if stock else 0,
            },
        )
    if not inventory.reserve(product_id, quantity, variant_id=variant_id):
        raise HTTPException(
            status_code=409,
            detail="Stock changed before the order could be placed. Please try again.",
        )
    order = OrderORM(
        order_id=f"SP-{utcnow():%y%m%d}-{token_hex(3).upper()}",
        customer_id=customer_id,
        customer_phone=customer_phone,
        product_id=product.id,
        variant_id=variant_id,
        product_name=product.name,
        quantity=quantity,
        unit_price=product.price,
        status="awaiting_payment",
        created_at=utcnow(),
    )
    try:
        db.add(order)
        db.commit()
        db.refresh(order)
        payment = razorpay_gateway.create_payment_link(
            internal_order_id=order.order_id,
            amount_paise=round(order.unit_price * quantity * 100),
            description=f"{quantity} x {product.name}",
            customer_phone=customer_phone,
        )
        order.razorpay_payment_link_id = payment["id"]
        order.payment_url = payment["short_url"]
        order.status = "pending_payment"
        db.commit()
    except Exception:
        db.rollback()
        try:
            inventory.adjust_stock(product_id, quantity, "DM payment-link creation failed")
            if order.id:
                db.delete(order)
                db.commit()
        except Exception:
            db.rollback()
        raise
    return order_payload(order)


def order_payload(order: OrderORM) -> dict:
    return {
        "order_id": order.order_id,
        "customer_id": order.customer_id,
        "customer_name": order.customer_name,
        "customer_phone": order.customer_phone,
        "shipping_address": order.shipping_address,
        "postal_code": order.postal_code,
        "shipping_city": order.shipping_city,
        "shipping_state": order.shipping_state,
        "customer_email": order.customer_email,
        "product_id": order.product_id,
        "product_name": order.product_name,
        "variant_id": order.variant_id,
        "external_order_id": order.external_order_id,
        "quantity": order.quantity,
        "unit_price": order.unit_price,
        "total": order.quantity * order.unit_price,
        "status": order.status,
        "razorpay_order_id": order.razorpay_order_id,
        "razorpay_payment_link_id": order.razorpay_payment_link_id,
        "payment_url": order.payment_url,
        "razorpay_payment_id": order.razorpay_payment_id,
        "shipment_id": order.shipment_id,
        "awb_code": order.awb_code,
        "courier_name": order.courier_name,
        "label_url": order.label_url,
        "tracking_url": order.tracking_url,
        "idempotency_key": order.idempotency_key,
        "created_at": order.created_at.isoformat(),
    }


def send_customer_order_status_message(
    db: Session, order: OrderORM, status_type: str, details: dict | None = None
) -> str:
    """Record and dispatch customer status notification for paid, shipped, tracking, or expired."""
    details = details or {}
    if status_type == "paid":
        msg_text = (
            f"Payment confirmed! ✨ Your order {order.order_id} for {order.product_name} is now placed and confirmed. "
            f"We're preparing it for dispatch!"
        )
    elif status_type == "shipped":
        courier = details.get("courier_name") or order.courier_name or "courier"
        awb = details.get("awb_code") or order.awb_code or "N/A"
        track_url = details.get("tracking_url") or order.tracking_url or ""
        track_suffix = f" Track your delivery here: {track_url}" if track_url else ""
        msg_text = (
            f"Your order {order.order_id} has been shipped via {courier}. "
            f"Tracking number: {awb}.{track_suffix}"
        )
    elif status_type == "expired":
        msg_text = (
            f"Your reservation for order {order.order_id} ({order.product_name}) has expired "
            f"and the item has been returned to stock."
        )
    else:
        msg_text = f"Order {order.order_id} update: status is {order.status}."

    # 1. If conversation exists for customer, record message in thread
    if order.customer_id_hash:
        conv = (
            db.query(ConversationORM)
            .filter(ConversationORM.customer_id_hash == order.customer_id_hash)
            .first()
        )
        if conv:
            status_msg = MessageORM(
                conversation_id=conv.id,
                message_id=f"status-{order.order_id}-{status_type}-{token_hex(4)}",
                sender="agent",
                text=msg_text,
                intent="order_status",
                product_id=order.product_id,
                confidence=1.0,
                delivery_status="sent" if conv.channel == "website" else "pending",
                timestamp=utcnow(),
            )
            db.add(status_msg)

    # 2. Record in WebhookOutboxORM for external delivery (Meta / WhatsApp)
    outbox_key = f"order-status:{order.order_id}:{status_type}:{token_hex(4)}"
    db.add(
        WebhookOutboxORM(
            event_key=outbox_key,
            event_type="order_status",
            payload=json.dumps(
                {
                    "order_id": order.order_id,
                    "customer_id": order.customer_id,
                    "status_type": status_type,
                    "message": msg_text,
                    "phone": order.customer_phone,
                }
            ),
        )
    )
    return msg_text


def restore_unpaid_order_stock(db: Session, order: OrderORM, target_status: str) -> bool:
    """Atomically restore stock once, only while the order is still unpaid."""
    claim = db.execute(
        update(OrderORM)
        .where(
            OrderORM.order_id == order.order_id,
            OrderORM.stock_restored.is_(False),
            OrderORM.status.in_(["awaiting_payment", "pending_payment"]),
        )
        .values(stock_restored=True, status=target_status)
    )
    if claim.rowcount != 1:
        return False
    stock_update = db.execute(
        update(InventoryItemORM)
        .where(
            InventoryItemORM.product_id == order.product_id,
        )
        .values(quantity=InventoryItemORM.quantity + order.quantity, updated_at=utcnow())
    )
    if stock_update.rowcount != 1:
        db.rollback()
        raise RuntimeError("Could not restore stock for an unpaid order.")

    if order.variant_id:
        db.execute(
            update(ProductVariantORM)
            .where(
                or_(
                    ProductVariantORM.id == order.variant_id,
                    ProductVariantORM.external_variant_id == order.variant_id,
                ),
                ProductVariantORM.product_id == order.product_id,
            )
            .values(quantity=ProductVariantORM.quantity + order.quantity, updated_at=utcnow())
        )

    db.add(
        InventoryAuditORM(
            product_id=order.product_id,
            field="stock",
            old_value="reserved",
            new_value=f"restored:{order.quantity}",
            reason=f"Order {target_status}",
        )
    )
    db.commit()
    return True


def expire_unpaid_orders(db: Session, now=None, ttl_minutes: int | None = None) -> int:
    """Cancel unpaid orders beyond the configured hold window and restore stock."""
    hold = (
        ttl_minutes
        if ttl_minutes is not None
        else (tenant_setting("ORDER_EXPIRY_MINUTES") or settings.ORDER_EXPIRY_MINUTES)
    )
    cutoff = (now or utcnow()) - timedelta(minutes=int(hold))
    orders = (
        db.query(OrderORM)
        .filter(
            OrderORM.status.in_(["awaiting_payment", "pending_payment"]),
            OrderORM.stock_restored.is_(False),
            OrderORM.created_at <= cutoff,
        )
        .with_for_update(skip_locked=True)
        .all()
    )
    expired = 0
    for order in orders:
        if restore_unpaid_order_stock(db, order, "cancelled"):
            send_customer_order_status_message(db, order, "expired")
            expired += 1
    if expired > 0:
        db.commit()
    return expired


def _expire_unpaid_orders_scheduled() -> None:
    with SessionLocal() as db:
        from db.tenant_scope import current_tenant_id

        all_token = current_tenant_id.set("*")
        try:
            expire_unpaid_orders(db)
        finally:
            current_tenant_id.reset(all_token)


async def order_expiry_scheduler() -> None:
    """Run periodic unpaid-order expiry checks using fresh database sessions."""
    import asyncio

    while True:
        try:
            await asyncio.to_thread(_expire_unpaid_orders_scheduled)
        except Exception:
            logger.exception("Unpaid order expiry pass failed.")
        await asyncio.sleep(60)


@router.post("", status_code=status.HTTP_201_CREATED)
@limiter.limit(settings.ORDER_IP_RATE_LIMIT)
@limiter.limit(settings.ORDER_SESSION_RATE_LIMIT, key_func=get_session_rate_key)
@limiter.limit(settings.ORDER_TENANT_RATE_LIMIT, key_func=get_tenant_rate_key)
def create_order(
    payload: PlaceOrderPayload,
    request: Request,
    db: Session = Depends(get_db),
    inventory: InventoryService = Depends(get_inventory_service),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict:
    if settings.APP_ENV == "production" and (
        not razorpay_gateway.configured or not tenant_setting("RAZORPAY_WEBHOOK_SECRET")
    ):
        raise HTTPException(status_code=503, detail="Online payments are not configured.")
    key = idempotency_key if isinstance(idempotency_key, str) and idempotency_key else None
    if not key and request and hasattr(request, "headers"):
        key = request.headers.get("Idempotency-Key") or request.headers.get("idempotency-key")
    if key:
        existing = db.query(OrderORM).filter(OrderORM.idempotency_key == key).first()
        if existing:
            res = order_payload(existing)
            if existing.razorpay_order_id:
                res["payment"] = {
                    "provider": "razorpay",
                    "key_id": tenant_setting("RAZORPAY_KEY_ID"),
                    "order_id": existing.razorpay_order_id,
                    "amount": round(existing.unit_price * existing.quantity * 100),
                    "currency": "INR",
                }
            return res
    result = place_order_record(
        db,
        inventory,
        customer_id=payload.customer_id,
        product_id=payload.product_id,
        quantity=payload.quantity,
        variant_id=payload.variant_id,
        customer_name=payload.customer_name,
        customer_phone=payload.customer_phone,
        shipping_address=payload.shipping_address,
        postal_code=payload.postal_code,
        customer_email=payload.customer_email,
        shipping_city=payload.shipping_city,
        shipping_state=payload.shipping_state,
        idempotency_key=key,
    )
    if razorpay_gateway.configured:
        order = db.query(OrderORM).filter(OrderORM.order_id == result["order_id"]).one()
        try:
            payment = razorpay_gateway.create_order(
                internal_order_id=order.order_id,
                amount_paise=round(order.unit_price * order.quantity * 100),
            )
        except PaymentProviderError as exc:
            inventory.adjust_stock(
                order.product_id, order.quantity, "Payment order creation failed"
            )
            db.delete(order)
            db.commit()
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        order.razorpay_order_id = payment["id"]
        order.status = "pending_payment"
        db.commit()
        result = order_payload(order)
        result["payment"] = {
            "provider": "razorpay",
            "key_id": tenant_setting("RAZORPAY_KEY_ID"),
            "order_id": payment["id"],
            "amount": payment["amount"],
            "currency": payment["currency"],
        }
    elif settings.APP_ENV == "production":
        raise HTTPException(status_code=503, detail="Payment provider is unavailable.")
    return result


@router.post("/{order_id}/fulfill")
def create_fulfillment(
    order_id: str,
    payload: FulfillmentPayload,
    _seller: None = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict:
    order = db.query(OrderORM).filter(OrderORM.order_id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")
    if order.status != "paid":
        raise HTTPException(status_code=409, detail="Only paid orders can be sent for fulfillment.")
    if order.awb_code:
        return order_payload(order)
    missing = [
        label
        for label, value in (
            ("customer email", order.customer_email),
            ("delivery city", order.shipping_city),
            ("delivery state", order.shipping_state),
        )
        if not value
    ]
    if missing:
        raise HTTPException(
            status_code=422, detail=f"Add {' and '.join(missing)} before creating the shipment."
        )
    if not order.shipment_id:
        try:
            shipment = shiprocket.create_order(
                order_id=order.order_id,
                customer_name=order.customer_name or "Customer",
                phone=order.customer_phone or "",
                email=order.customer_email or "",
                address=order.shipping_address or "",
                city=order.shipping_city or "",
                state=order.shipping_state or "",
                postal_code=order.postal_code or "",
                product_name=order.product_name,
                quantity=order.quantity,
                unit_price=order.unit_price,
                length_cm=payload.package_length_cm,
                breadth_cm=payload.package_breadth_cm,
                height_cm=payload.package_height_cm,
                weight_kg=payload.package_weight_kg,
            )
        except ShippingProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        order.shipment_id = str(shipment["shipment_id"])
        order.tracking_url = (
            shipment.get("tracking_url") or shipment.get("track_url") or order.tracking_url
        )
        order.status = "shipment_created"
        db.commit()
    try:
        awb = shiprocket.assign_awb(order.shipment_id)
    except ShippingProviderError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Shipment exists in Shiprocket, but courier assignment failed: {exc}",
        ) from exc
    order.awb_code = str(awb["awb_code"])
    order.courier_name = awb.get("courier_name")
    order.tracking_url = awb.get("tracking_url") or awb.get("track_url") or order.tracking_url
    order.status = "courier_assigned"
    send_customer_order_status_message(
        db,
        order,
        "shipped",
        {
            "courier_name": order.courier_name,
            "awb_code": order.awb_code,
            "tracking_url": order.tracking_url,
        },
    )
    db.commit()
    try:
        order.label_url = shiprocket.generate_label(order.shipment_id)
        db.commit()
    except ShippingProviderError:
        # AWB assignment succeeded; allow the seller to retry label generation later.
        db.rollback()
    return order_payload(order)


@router.post("/{order_id}/label")
def retry_order_label(
    order_id: str, _seller: None = Depends(require_seller_access), db: Session = Depends(get_db)
) -> dict:
    """Generate/retry a label for an existing shipment after AWB assignment."""
    order = db.query(OrderORM).filter(OrderORM.order_id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")
    if not order.shipment_id:
        raise HTTPException(
            status_code=409, detail="Create a Shiprocket shipment before requesting a label."
        )
    if not order.awb_code:
        raise HTTPException(status_code=409, detail="Assign a courier before requesting a label.")
    if order.label_url:
        return order_payload(order)
    try:
        order.label_url = shiprocket.generate_label(order.shipment_id)
    except ShippingProviderError as exc:
        db.rollback()
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    db.commit()
    return order_payload(order)


@router.post("/{order_id}/pickup")
def schedule_shipment_pickup(
    order_id: str, _seller: None = Depends(require_seller_access), db: Session = Depends(get_db)
) -> dict:
    order = db.query(OrderORM).filter(OrderORM.order_id == order_id).first()
    if not order or not order.shipment_id:
        raise HTTPException(status_code=404, detail="Shipment not found.")
    if not order.awb_code:
        raise HTTPException(status_code=409, detail="Assign a courier before scheduling pickup.")
    if order.status == "pickup_scheduled":
        return order_payload(order)
    try:
        shiprocket.schedule_pickup(order.shipment_id)
    except ShippingProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    order.status = "pickup_scheduled"
    db.commit()
    return order_payload(order)


@router.get("/{order_id}/track")
def track_shipment(
    order_id: str, _seller: None = Depends(require_seller_access), db: Session = Depends(get_db)
) -> dict:
    order = db.query(OrderORM).filter(OrderORM.order_id == order_id).first()
    if not order or not order.awb_code:
        raise HTTPException(
            status_code=404, detail="Courier tracking is not available for this order yet."
        )
    try:
        tracking = shiprocket.track_awb(order.awb_code)
    except ShippingProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "order_id": order.order_id,
        "awb_code": order.awb_code,
        "courier_name": order.courier_name,
        "tracking": tracking,
    }


@router.post("/{order_id}/payment/verify")
def verify_payment(
    order_id: str, payload: PaymentVerificationPayload, db: Session = Depends(get_db)
) -> dict:
    order = db.query(OrderORM).filter(OrderORM.order_id == order_id).first()
    if (
        not order
        or not order.razorpay_order_id
        or order.razorpay_order_id != payload.razorpay_order_id
    ):
        raise HTTPException(status_code=404, detail="Payment order not found.")
    if not razorpay_gateway.verify_checkout_signature(
        payload.razorpay_order_id, payload.razorpay_payment_id, payload.razorpay_signature
    ):
        raise HTTPException(status_code=400, detail="Payment signature verification failed.")
    try:
        verified_payment = razorpay_gateway.fetch_payment(payload.razorpay_payment_id)
    except PaymentProviderError as exc:
        raise HTTPException(
            status_code=502, detail="Payment status verification is temporarily unavailable."
        ) from exc
    if (
        verified_payment.get("order_id") != order.razorpay_order_id
        or verified_payment.get("status") != "captured"
    ):
        raise HTTPException(status_code=409, detail="Payment is not captured yet.")
    if order.status != "paid":
        order.razorpay_payment_id = payload.razorpay_payment_id
        order.status = "paid"
        send_customer_order_status_message(db, order, "paid")
        db.commit()
    return order_payload(order)


@webhook_router.post("/razorpay", include_in_schema=False)
async def razorpay_webhook(
    request: Request,
    signature: str | None = Header(default=None, alias="X-Razorpay-Signature"),
    event_id: str | None = Header(default=None, alias="X-Razorpay-Event-Id"),
    db: Session = Depends(get_db),
) -> dict:
    raw_body = await request.body()
    if len(raw_body) > 1024 * 1024:
        raise HTTPException(status_code=413, detail="Payment webhook payload exceeds 1 MB.")
    if not razorpay_gateway.verify_webhook_signature(raw_body, signature):
        raise HTTPException(status_code=401, detail="Invalid payment webhook signature.")
    if not event_id or len(event_id) > 128:
        raise HTTPException(status_code=400, detail="A valid Razorpay event ID is required.")
    try:
        event = json.loads(raw_body)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid payment webhook payload.") from exc
    if not isinstance(event, dict):
        raise HTTPException(status_code=400, detail="Invalid payment webhook payload.")
    event_type = event.get("event", "unknown")
    tenant_id = current_tenant_id.get()
    db.add(RazorpayEventORM(tenant_id=tenant_id, event_id=event_id, event_type=event_type))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        if db.query(RazorpayEventORM).filter_by(tenant_id=tenant_id, event_id=event_id).first():
            return {"status": "already_processed", "event_id": event_id}
        raise HTTPException(
            status_code=503, detail="Payment event could not be recorded; retry delivery."
        )
    if event_type.startswith("subscription.") or (
        event_type == "payment.failed"
        and (
            "subscription"
            in str(
                event.get("payload", {}).get("payment", {}).get("entity", {}).get("description", "")
            )
            or "subscription" in event.get("payload", {})
        )
    ):
        from api.routes_billing import process_subscription_webhook_payload

        return process_subscription_webhook_payload(db, event, event_id)

    if event_type not in ("payment.captured", "payment.failed", "payment_link.paid"):
        db.commit()
        return {"status": "ignored", "event_id": event_id}
    try:
        payload = event["payload"]
        payment = (
            payload["payment_link"]["entity"]
            if event_type == "payment_link.paid"
            else payload["payment"]["entity"]
        )
        if not isinstance(payment, dict):
            raise TypeError
    except (KeyError, TypeError) as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail="Invalid payment webhook payload.") from exc
    if event_type == "payment_link.paid":
        order = (
            db.query(OrderORM)
            .filter(
                OrderORM.razorpay_payment_link_id == payment.get("id"),
                OrderORM.order_id == payment.get("reference_id"),
            )
            .with_for_update()
            .first()
        )
    else:
        external_order_id = payment.get("order_id")
        link_id = payment.get("payment_link_id")
        query = db.query(OrderORM)
        if external_order_id:
            query = query.filter(OrderORM.razorpay_order_id == external_order_id)
        elif link_id:
            query = query.filter(OrderORM.razorpay_payment_link_id == link_id)
        else:
            query = None
        order = query.with_for_update().first() if query is not None else None
    if not order:
        db.commit()
        return {"status": "ignored"}
    if event_type in ("payment.captured", "payment_link.paid"):
        expected_amount = round(order.unit_price * order.quantity * 100)
        amount = (
            payment.get("amount")
            if event_type == "payment.captured"
            else payment.get("amount_paid", payment.get("amount"))
        )
        currency = payment.get("currency", "INR")
        if amount != expected_amount or currency != "INR":
            raise HTTPException(status_code=400, detail="Captured amount does not match the order.")
        if order.stock_restored:
            order.status = "payment_review"
            order.razorpay_payment_id = (
                event["payload"].get("payment", {}).get("entity", {}).get("id")
                if event_type == "payment_link.paid"
                else payment.get("id")
            )
            db.add(
                WebhookOutboxORM(
                    event_key=f"late-payment:{event_id}",
                    event_type="seller_escalation",
                    payload=json.dumps(
                        {
                            "conversation_id": None,
                            "message_id": event_id,
                            "reason": f"Payment arrived after stock reservation expired for order {order.order_id}. Review refund or restock.",
                        }
                    ),
                )
            )
        elif order.status in ("awaiting_payment", "pending_payment"):
            order.status = "paid"
            order.razorpay_payment_id = (
                event["payload"].get("payment", {}).get("entity", {}).get("id")
                if event_type == "payment_link.paid"
                else payment.get("id")
            )
            send_customer_order_status_message(db, order, "paid")
            try:
                from agents.inventory.factory import get_inventory_service_for_tenant

                inv_service = get_inventory_service_for_tenant(tenant_id, db=db)
                if hasattr(inv_service, "create_order"):
                    store_order = inv_service.create_order(
                        {
                            "line_items": [
                                {
                                    "variant_id": order.variant_id or order.product_id,
                                    "quantity": order.quantity,
                                    "price": str(order.unit_price),
                                }
                            ],
                            "customer": {
                                "first_name": order.customer_name or "Customer",
                                "phone": order.customer_phone,
                                "email": order.customer_email,
                            },
                            "shipping_address": {
                                "address1": order.shipping_address or "Address",
                                "city": order.shipping_city or "Bengaluru",
                                "zip": order.postal_code or "560001",
                            },
                            "financial_status": "paid",
                        }
                    )
                    if store_order and store_order.get("external_order_id"):
                        order.external_order_id = str(store_order["external_order_id"])
            except Exception as exc:
                logger.warning("Could not sync order back to external store: %s", exc)
    elif event_type == "payment.failed" and order.status != "paid":
        if not restore_unpaid_order_stock(db, order, "payment_failed"):
            db.commit()
        return {"status": "processed"}
    db.commit()
    return {"status": "processed"}


@router.get("")
def list_orders(
    customer_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    _seller: None = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> list[dict]:
    query = db.query(OrderORM)
    cid = customer_id if isinstance(customer_id, str) else None
    limit_val = limit if isinstance(limit, int) else 50
    offset_val = offset if isinstance(offset, int) else 0
    if cid:
        query = query.filter(
            OrderORM.customer_id_hash == customer_lookup_hash(cid, current_tenant_id.get())
        )
    return [
        order_payload(o)
        for o in query.order_by(OrderORM.created_at.desc())
        .offset(offset_val)
        .limit(limit_val)
        .all()
    ]
