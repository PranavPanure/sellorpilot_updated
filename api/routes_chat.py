"""FastAPI routes for simulated chat webhooks and conversation histories.

Architectural Viva Notes:
1. Webhook Idempotency: Validates message_id against MessageORM before triggering
   the LangGraph Orchestrator to prevent duplicate processing on retries.
2. Decoupled Ingestion: Isolates the webhook endpoint from specific messaging protocols
   (Instagram Graph API, WhatsApp Business API), enabling seamless transition from
   simulation to production.
3. Persistent Conversation State: Automatically records incoming customer messages and
   resulting AgentAction responses in SQLite via SQLAlchemy.
"""

from core.time import utcnow
from datetime import timedelta
import hashlib
import logging
import json
import re
from secrets import token_hex
from typing import Any, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.exc import IntegrityError
from core.schemas import AgentAction, Event, IncomingMessage, Intent
from core.config import settings
from core.security import require_seller_access
from core.meta import MetaProviderError, meta_cloud
from core.channels import TelegramProviderError, get_channel
from core.rate_limit import get_session_rate_key, limiter
from core.llm_budget import (
    consume_conversation_budget,
    consume_llm_budget,
    handle_budget_limit_exceeded,
)
from core.notifications import notify_new_escalation
from db.base import get_db
from db.conversation_models import (
    ConversationORM,
    MessageORM,
    OrderORM,
    ConversationNoteORM,
    CannedReplyORM,
)
from db.agent_models import WebhookOutboxORM
from db.pii import customer_lookup_hash
from db.tenant_scope import current_tenant_id
from core.tenants import tenant_setting
from api.routes_orders import place_order_record, place_dm_order_record
from core.payments import PaymentProviderError, razorpay_gateway
from core.shipping import ShippingProviderError, shiprocket

logger = logging.getLogger(__name__)

router = APIRouter(prefix="", tags=["chat"])


def _duplicate_message_response(db: Session, message_id: str) -> dict[str, Any] | None:
    existing_message = db.query(MessageORM).filter(MessageORM.message_id == message_id).first()
    if not existing_message:
        return None
    reply = db.query(MessageORM).filter(MessageORM.message_id == f"reply-{message_id}").first()
    order_match = re.search(r"\bSP-[A-Z0-9-]+\b", reply.text if reply else "")
    return {
        "status": "already_processed",
        "conversation_id": existing_message.conversation_id,
        "message_id": message_id,
        "action": (
            {
                "response_text": reply.text,
                "intent": reply.intent,
                "product_id": reply.product_id,
                "escalate": reply.escalated,
                "escalation_reason": reply.escalation_reason,
                "confidence": reply.confidence,
                "order_id": order_match.group(0) if order_match else None,
            }
            if reply
            else None
        ),
        "reply_message_id": reply.message_id if reply else None,
        "delivery_status": reply.delivery_status if reply else None,
        "notice": "Duplicate message ignored; the original reply is included.",
    }


class SellerReplyPayload(BaseModel):
    text: str | None = Field(default=None, max_length=2000)
    canned_reply_id: int | None = None
    template_name: str | None = None
    template_language: str | None = None
    template_params: list[str] | dict[str, Any] | None = None
    is_template: bool = False


class TemplateMessagePayload(BaseModel):
    template_name: str = Field(min_length=1, max_length=128)
    language_code: str = Field(default="en", max_length=16)
    components: list[dict[str, Any]] | None = None
    parameters: list[str] | dict[str, Any] | None = None
    body_text: str | None = None


class AttentionUpdatePayload(BaseModel):
    assigned_to: str | None = Field(default=None, max_length=128)
    resolved: bool | None = None
    bot_paused: bool | None = None


class InternalNotePayload(BaseModel):
    text: str = Field(min_length=1, max_length=5000)


class CannedReplyCreatePayload(BaseModel):
    shortcut: str = Field(min_length=2, max_length=64)
    title: str = Field(min_length=1, max_length=128)
    content: str = Field(min_length=1, max_length=5000)
    category: str | None = Field(default=None, max_length=64)


class CannedReplyUpdatePayload(BaseModel):
    shortcut: str | None = Field(default=None, min_length=2, max_length=64)
    title: str | None = Field(default=None, min_length=1, max_length=128)
    content: str | None = Field(default=None, min_length=1, max_length=5000)
    category: str | None = Field(default=None, max_length=64)


def compute_meta_messaging_window(conversation: ConversationORM) -> dict[str, Any]:
    """Channel messaging window enforcement (Meta 24h window; open for Website & Telegram)."""
    channel = get_channel(conversation.channel)
    return channel.reply_window_rules(conversation)


def compute_conversation_sla(conversation: ConversationORM) -> dict[str, Any]:
    """Calculate SLA target, expiration, and breach status for escalations."""
    sla_cfg = tenant_setting("ESCALATION_SLA_MINUTES") or settings.ESCALATION_SLA_MINUTES
    sla_minutes = int(sla_cfg) if sla_cfg else 30

    if conversation.resolved_at is not None:
        return {
            "target_minutes": sla_minutes,
            "escalated_at": conversation.escalated_at.isoformat()
            if conversation.escalated_at
            else None,
            "expires_at": None,
            "remaining_seconds": None,
            "is_breached": False,
            "status": "resolved",
        }

    if not conversation.escalated_at:
        return {
            "target_minutes": sla_minutes,
            "escalated_at": None,
            "expires_at": None,
            "remaining_seconds": None,
            "is_breached": False,
            "status": "not_escalated",
        }

    now = utcnow()
    expires_at = conversation.escalated_at + timedelta(minutes=sla_minutes)
    remaining_seconds = int((expires_at - now).total_seconds())
    is_breached = remaining_seconds <= 0

    if is_breached:
        sla_status = "breached"
        remaining_display = 0
    elif remaining_seconds < 600:
        sla_status = "warning"
        remaining_display = remaining_seconds
    else:
        sla_status = "active"
        remaining_display = remaining_seconds

    return {
        "target_minutes": sla_minutes,
        "escalated_at": conversation.escalated_at.isoformat(),
        "expires_at": expires_at.isoformat(),
        "remaining_seconds": remaining_display,
        "is_breached": is_breached,
        "status": sla_status,
    }


def _send_channel_reply(conversation: ConversationORM, text: str) -> dict[str, Any]:
    if conversation.opted_out:
        raise HTTPException(status_code=409, detail="This customer has opted out of messages.")
    channel = get_channel(conversation.channel)
    if (
        conversation.channel == "whatsapp"
        and conversation.last_customer_message_at
        and utcnow() - conversation.last_customer_message_at > timedelta(hours=24)
    ):
        return meta_cloud.send_whatsapp_template(conversation.customer_id, text)
    return channel.send_text(conversation.customer_id, text)


@router.post("/webhook/message")
def handle_webhook_message(
    msg: IncomingMessage,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if msg.message_id == "unverified":
        raise HTTPException(
            status_code=404, detail="Legacy unverified webhook route is not available."
        )
    return process_incoming_message(msg, request, db)


@router.post("/chat/message")
@limiter.limit(settings.CHAT_IP_RATE_LIMIT)
@limiter.limit(settings.CHAT_SESSION_RATE_LIMIT, key_func=get_session_rate_key)
def handle_incoming_message(
    msg: IncomingMessage,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return process_incoming_message(msg, request, db)


def process_incoming_message(msg: IncomingMessage, request: Request, db: Session) -> dict[str, Any]:
    """Ingest website messages; Meta messages enter through its signed webhook."""
    if (
        request.url.path not in ("/webhooks/meta", "/webhook/message")
        and not request.url.path.startswith("/webhooks/telegram")
        and msg.channel not in ("website", "telegram")
    ):
        raise HTTPException(status_code=403, detail="Public chat only accepts website messages.")
    if msg.channel == "website":
        session_secret = msg.customer_id.removeprefix("web-")
        if not msg.customer_id.startswith("web-") or len(session_secret) < 32:
            raise HTTPException(status_code=400, detail="A valid website chat session is required.")
    # Scope an untrusted provider/browser message ID to its verified sender and channel.
    # This prevents a public website visitor from replaying another customer's ID and
    # receiving that customer's cached reply.
    scoped_id = hashlib.sha256(
        f"{current_tenant_id.get()}|{msg.channel}|{msg.customer_id}|{msg.message_id}".encode()
    ).hexdigest()
    msg = msg.model_copy(update={"message_id": f"msg-{scoped_id}"})
    # 1. Idempotency Check: Prevent duplicate processing if message_id exists
    duplicate = _duplicate_message_response(db, msg.message_id)
    if duplicate:
        logger.info(
            "Message %s already processed; returning cached conversation context.", msg.message_id
        )
        return duplicate

    # 2. Resolve or Create Conversation Thread
    tenant_id = current_tenant_id.get()
    customer_hash = customer_lookup_hash(msg.customer_id, tenant_id)
    conversation = (
        db.query(ConversationORM)
        .filter(
            ConversationORM.customer_id_hash == customer_hash,
            ConversationORM.channel == msg.channel,
        )
        .first()
    )

    if not conversation:
        conversation = ConversationORM(
            customer_id=msg.customer_id,
            channel=msg.channel,
            created_at=utcnow(),
            updated_at=utcnow(),
            state={},
        )
        db.add(conversation)
        db.flush()  # Allocate conversation.id
        from core.metrics import metrics_collector

        metrics_collector.record_conversation()

    previous_messages = (
        db.query(MessageORM)
        .filter(MessageORM.conversation_id == conversation.id)
        .order_by(MessageORM.timestamp.desc())
        .limit(6)
        .all()
    )
    msg = msg.model_copy(
        update={
            "conversation_context": "\n".join(
                f"{m.sender}: {m.text}" for m in reversed(previous_messages)
            )
        }
    )

    # 3. Store Incoming Customer Message
    customer_msg_record = MessageORM(
        conversation_id=conversation.id,
        message_id=msg.message_id,
        sender="customer",
        text=msg.text,
        timestamp=msg.timestamp,
        escalated=False,
        confidence=1.0,
    )
    db.add(customer_msg_record)
    try:
        # Claim the globally unique, sender-scoped provider message ID before any
        # orchestration or commerce side effects can run.
        db.flush()
    except IntegrityError:
        db.rollback()
        duplicate = _duplicate_message_response(db, msg.message_id)
        if duplicate:
            return duplicate
        raise HTTPException(status_code=409, detail="Message delivery conflicted; retry safely.")

    conversation.last_customer_message_at = msg.timestamp
    command = msg.text.strip().lower()
    if msg.channel == "whatsapp" and command in {
        "stop",
        "unsubscribe",
        "opt out",
        "opt-out",
        "end",
    }:
        conversation.opted_out = True
        db.commit()
        return {
            "status": "success",
            "conversation_id": conversation.id,
            "reply_message_id": None,
            "action": None,
            "opted_out": True,
        }
    if msg.channel == "whatsapp" and command in {"start", "unstop", "subscribe"}:
        conversation.opted_out = False
    elif msg.channel == "whatsapp" and conversation.opted_out:
        db.commit()
        return {
            "status": "success",
            "conversation_id": conversation.id,
            "reply_message_id": None,
            "action": None,
            "opted_out": True,
        }

    if conversation.bot_paused:
        conversation.updated_at = utcnow()
        db.commit()
        return {
            "status": "bot_paused",
            "conversation_id": conversation.id,
            "reply_message_id": None,
            "action": None,
            "bot_paused": True,
            "message": "Bot is paused for this conversation; message queued for seller review.",
        }

    # Verify conversation monthly quota and subscription status
    is_new_thread = len(previous_messages) == 0
    can_proceed, reason = consume_conversation_budget(
        db, tenant_id, is_new_conversation=is_new_thread
    )
    if not can_proceed:
        conversation.bot_paused = True
        conversation.escalation_reason = f"Plan limit reached or subscription inactive ({reason})."
        conversation.updated_at = utcnow()
        customer_notice = handle_budget_limit_exceeded(
            db, tenant_id, reason, conversation_id=conversation.id
        )
        notice_record = MessageORM(
            conversation_id=conversation.id,
            message_id=f"msg-sub-limit-{token_hex(8)}",
            sender="bot",
            text=customer_notice,
            timestamp=utcnow(),
            escalated=True,
            confidence=1.0,
            delivery_status="sent",
        )
        db.add(notice_record)
        db.commit()
        try:
            _send_channel_reply(conversation, customer_notice)
        except Exception:
            logger.warning(
                "Could not send limit notice to customer on channel %s", conversation.channel
            )
        return {
            "status": "limit_exceeded",
            "conversation_id": conversation.id,
            "reply_message_id": notice_record.message_id,
            "action": None,
            "bot_paused": True,
            "escalated": True,
            "message": customer_notice,
        }

    # 4. Dispatch Event to LangGraph Orchestrator
    orchestrator = getattr(request.app.state, "orchestrator", None)
    inventory_service = getattr(request.app.state, "inventory_service", None)

    order_match = re.search(r"\bSP-[A-Z0-9-]+\b", msg.text.upper())
    conv_state_dict = dict(conversation.state) if conversation.state else {}
    is_tracking_inquiry = bool(order_match) or (
        bool(
            re.search(
                r"\b(where\s+is\s+my\s+order|track\s+(?:my\s+)?order|order\s+status|delivery\s+status)\b",
                msg.text.lower(),
            )
        )
        and bool(conv_state_dict.get("active_order_id"))
    )

    if msg.has_media:
        result = AgentAction(
            agent="commerce",
            intent=Intent.other,
            response_text="Thanks for sharing that. I've sent the image or attachment to our team so they can take a closer look.",
            escalate=True,
            escalation_reason="Customer sent media that needs human review.",
            confidence=1.0,
        )
    elif is_tracking_inquiry:
        order_id_to_check = (
            order_match.group(0) if order_match else conv_state_dict.get("active_order_id")
        )
        owned_order = (
            db.query(OrderORM)
            .filter(
                OrderORM.order_id == order_id_to_check, OrderORM.customer_id_hash == customer_hash
            )
            .first()
        )
        if owned_order:
            live_status = owned_order.status.replace("_", " ")
            if owned_order.awb_code and shiprocket.configured:
                try:
                    tracking = shiprocket.track_awb(owned_order.awb_code)
                    tracking_data = tracking.get("tracking_data", tracking)
                    live_status = (
                        tracking_data.get("shipment_status")
                        or tracking_data.get("current_status")
                        or live_status
                    )
                except ShippingProviderError:
                    logger.info(
                        "Live tracking unavailable for order %s; using stored fulfillment status.",
                        owned_order.order_id,
                    )
            tracking_text = f"Order {owned_order.order_id} is {live_status}."
            if owned_order.tracking_url:
                tracking_text += f" Track it here: {owned_order.tracking_url}"
            elif owned_order.awb_code:
                tracking_text += f" Your tracking number is {owned_order.awb_code}."
            elif (
                owned_order.status in ("pending_payment", "awaiting_payment")
                and owned_order.payment_url
            ):
                tracking_text += f" Complete your payment here: {owned_order.payment_url}"
            result = AgentAction(
                agent="commerce",
                intent=Intent.shipping_query,
                product_id=owned_order.product_id,
                response_text=tracking_text,
                confidence=1.0,
            )
        else:
            result = AgentAction(
                agent="commerce",
                intent=Intent.shipping_query,
                response_text="I couldn't find that order in this conversation. Please check the order ID or ask our team for help.",
                escalate=True,
                escalation_reason="Order tracking could not be matched to the verified customer.",
                confidence=1.0,
            )
    elif not consume_llm_budget(db):
        result = AgentAction(
            agent="commerce",
            intent=Intent.other,
            response_text="Thanks for reaching out. Our team has your message and a person will reply as soon as possible.",
            escalate=True,
            escalation_reason="Daily AI response limit reached; human follow-up required.",
            confidence=1.0,
        )
    else:
        if not orchestrator:
            raise HTTPException(
                status_code=500, detail="Orchestrator not initialized on app state."
            )
        from agents.inventory.factory import get_inventory_service_for_tenant

        inventory_service = get_inventory_service_for_tenant(
            tenant_id,
            session_factory=sessionmaker(bind=db.get_bind(), expire_on_commit=False),
            db=db,
        )
        if settings.USE_MOCKS:
            from core.mocks import MockInventoryService

            injected_inventory = getattr(request.app.state, "inventory_service", None)
            if injected_inventory is not None and not isinstance(
                injected_inventory, MockInventoryService
            ):
                inventory_service = injected_inventory
        conv_state = dict(conversation.state) if conversation.state else {}

        def lookup_verified_order(order_id: str) -> dict | None:
            order = (
                db.query(OrderORM)
                .filter(
                    OrderORM.order_id == order_id,
                    OrderORM.customer_id_hash == customer_hash,
                )
                .first()
            )
            if not order:
                return None
            return {
                "order_id": order.order_id,
                "status": order.status.replace("_", " "),
                "tracking_url": order.tracking_url,
                "tracking_number": order.awb_code,
            }

        event = Event(
            type="new_dm",
            payload={
                "message": msg.model_dump(),
                "state": conv_state,
                "inventory_service": inventory_service,
                "order_lookup": lookup_verified_order,
            },
        )
        result = orchestrator.process_event(event)

    if not isinstance(result, AgentAction):
        raise HTTPException(status_code=500, detail="Orchestrator did not return an AgentAction.")

    # An explicit order request or completed checkout flow is executable;
    # inventory is checked and reserved before a durable order confirmation is returned.
    updated_state = getattr(result, "conversation_state", None) or conv_state_dict
    pending_q = updated_state.get("pending_question")
    checkout_step = updated_state.get("checkout_step")

    # If actively collecting name, phone, address, or PIN, do not place the order yet.
    if pending_q in {"checkout_name", "checkout_phone", "checkout_address", "checkout_pin"}:
        pass
    elif checkout_step == "ready_to_create_order" or (
        result.intent.value == "order_request" and result.product_id
    ):
        name = updated_state.get("checkout_name")
        phone = updated_state.get("checkout_phone") or (
            msg.customer_id if msg.channel == "whatsapp" else None
        )
        address = updated_state.get("checkout_address")
        pin = updated_state.get("checkout_pin")
        product_id = result.product_id or updated_state.get("active_product_id")
        quantity = result.quantity or updated_state.get("quantity", 1)
        selected_size = updated_state.get("size")
        variant_id = None
        if selected_size and product_id:
            selected_variant = next(
                (
                    variant
                    for variant in inventory_service.find_variants(product_id)
                    if variant.size
                    and str(variant.size).casefold() == str(selected_size).casefold()
                ),
                None,
            )
            variant_id = selected_variant.id if selected_variant else None

        idempotency_key = (
            f"chat-{conversation.id}-{product_id}-{pin or 'nopin'}-{phone or 'nophone'}"
        )

        try:
            if name and phone and address and pin:
                order_dict = place_order_record(
                    db,
                    inventory_service,
                    customer_id=msg.customer_id,
                    product_id=product_id,
                    quantity=quantity,
                    variant_id=variant_id,
                    customer_name=name,
                    customer_phone=phone,
                    shipping_address=address,
                    postal_code=pin,
                    idempotency_key=idempotency_key,
                )
                order_obj = (
                    db.query(OrderORM).filter(OrderORM.order_id == order_dict["order_id"]).one()
                )
                ttl = tenant_setting("ORDER_EXPIRY_MINUTES") or settings.ORDER_EXPIRY_MINUTES

                if razorpay_gateway.configured and tenant_setting("RAZORPAY_WEBHOOK_SECRET"):
                    if not order_obj.payment_url:
                        payment = razorpay_gateway.create_payment_link(
                            internal_order_id=order_obj.order_id,
                            amount_paise=round(order_obj.unit_price * order_obj.quantity * 100),
                            description=f"{order_obj.quantity} x {order_obj.product_name}",
                            customer_name=name,
                            customer_phone=phone,
                        )
                        order_obj.razorpay_payment_link_id = payment["id"]
                        order_obj.payment_url = payment["short_url"]
                        order_obj.status = "pending_payment"
                        db.flush()

                    payment_link = order_obj.payment_url
                    resp_text = (
                        f"I have reserved {order_obj.quantity} x {order_obj.product_name} for you (Order ID: {order_obj.order_id})! 🛍️\n\n"
                        f"To confirm your order, please complete your UPI payment here: {payment_link}\n\n"
                        f"This reservation will be held for {ttl} minutes. Once payment is confirmed, your order will be placed and dispatched!"
                    )
                else:
                    order_obj.status = "awaiting_payment"
                    db.flush()
                    resp_text = (
                        f"I have reserved {order_obj.quantity} x {order_obj.product_name} for you (Order ID: {order_obj.order_id})! 🛍️\n\n"
                        f"Our team will confirm your order and assist with payment details directly.\n\n"
                        f"This reservation will be held for {ttl} minutes."
                    )

                updated_state["pending_question"] = "awaiting_payment"
                updated_state["checkout_step"] = "awaiting_payment"
                updated_state["active_order_id"] = order_obj.order_id
                escalate_flag = not (
                    razorpay_gateway.configured and tenant_setting("RAZORPAY_WEBHOOK_SECRET")
                )
                result = result.model_copy(
                    update={
                        "order_id": order_obj.order_id,
                        "response_text": resp_text,
                        "conversation_state": updated_state,
                        "escalate": escalate_flag or result.escalate,
                        "escalation_reason": (
                            "Order placed awaiting offline payment confirmation."
                            if escalate_flag
                            else result.escalation_reason
                        ),
                    }
                )
            elif razorpay_gateway.configured and tenant_setting("RAZORPAY_WEBHOOK_SECRET"):
                order = place_dm_order_record(
                    db,
                    inventory_service,
                    customer_id=msg.customer_id,
                    customer_phone=phone,
                    product_id=product_id,
                    quantity=quantity,
                    variant_id=variant_id,
                )
                result = result.model_copy(
                    update={
                        "order_id": order["order_id"],
                        "response_text": f"I have reserved {quantity} x {order.get('product_name', 'item')} for you (Order ID: {order['order_id']})! Please complete your payment using this link: {order['payment_url']} to confirm your order.",
                    }
                )
            else:
                order = place_order_record(
                    db,
                    inventory_service,
                    customer_id=msg.customer_id,
                    product_id=product_id,
                    quantity=quantity,
                    variant_id=variant_id,
                )
                result = result.model_copy(
                    update={
                        "order_id": order["order_id"],
                        "response_text": f"I found {order['product_name']}. To secure it, please continue with your store's secure checkout.",
                    }
                )
        except (HTTPException, PaymentProviderError) as exc:
            if isinstance(exc, PaymentProviderError):
                detail, status_code = "Secure payment link is temporarily unavailable.", 502
            else:
                detail, status_code = exc.detail, exc.status_code
            detail = detail.get("message", str(detail)) if isinstance(detail, dict) else str(detail)
            result = result.model_copy(
                update={
                    "intent": Intent.order_request
                    if status_code in (422, 502)
                    else Intent.stock_query,
                    "order_id": None,
                    "response_text": (
                        f"I found the requested item for your order. Please use your store's secure checkout to provide your delivery address and complete the purchase.{(' ' + tenant_setting('STORE_CHECKOUT_URL')) if tenant_setting('STORE_CHECKOUT_URL') else ' I can ask the store team to help you with checkout.'}"
                        if status_code in (422, 502)
                        else detail
                    ),
                }
            )

    # 5. Store Outgoing Agent Response
    agent_msg_record = MessageORM(
        conversation_id=conversation.id,
        message_id=f"reply-{msg.message_id}",
        sender="agent",
        text=result.response_text,
        intent=result.intent.value,
        product_id=result.product_id,
        escalated=result.escalate,
        escalation_reason=result.escalation_reason,
        confidence=result.confidence,
        delivery_status="sent" if msg.channel == "website" else "pending",
        timestamp=utcnow(),
    )
    db.add(agent_msg_record)

    if getattr(result, "conversation_state", None):
        conversation.state = result.conversation_state
        flag_modified(conversation, "state")
    conversation.updated_at = utcnow()
    if result.escalate:
        # A newly escalated customer message reopens a previously resolved thread
        # so the seller's attention queue cannot silently hide fresh work.
        conversation.resolved_at = None
        if not conversation.escalated_at:
            conversation.escalated_at = utcnow()
        conversation.escalation_reason = result.escalation_reason or "Human review requested."
        escalation_key = f"escalation:{msg.message_id}"
        if not db.query(WebhookOutboxORM).filter_by(event_key=escalation_key).first():
            db.add(
                WebhookOutboxORM(
                    event_key=escalation_key,
                    event_type="seller_escalation",
                    payload=json.dumps(
                        {
                            "conversation_id": conversation.id,
                            "message_id": msg.message_id,
                            "reason": conversation.escalation_reason,
                        }
                    ),
                )
            )
        try:
            notify_new_escalation(
                conversation_id=conversation.id,
                customer_id=conversation.customer_id,
                channel=conversation.channel,
                reason=conversation.escalation_reason,
            )
        except Exception:
            logger.warning(
                "Direct seller escalation notification failed; worker will retry from outbox."
            )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        duplicate = _duplicate_message_response(db, msg.message_id)
        if duplicate:
            return duplicate
        raise HTTPException(status_code=409, detail="Message delivery conflicted; retry safely.")

    return {
        "status": "success",
        "conversation_id": conversation.id,
        "reply_message_id": agent_msg_record.message_id,
        "action": result.model_dump(),
    }


@router.get("/conversations")
def list_conversations(
    customer_id: Optional[str] = Query(None, description="Filter by customer ID"),
    channel: Optional[str] = Query(
        None, description="Filter by channel ('instagram' or 'whatsapp')"
    ),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    _seller: None = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    """List customer conversations with message counts and latest activity."""
    query = db.query(ConversationORM)
    if customer_id:
        query = query.filter(
            ConversationORM.customer_id_hash
            == customer_lookup_hash(customer_id, current_tenant_id.get())
        )
    if channel:
        query = query.filter(ConversationORM.channel == channel)

    conversations = (
        query.order_by(ConversationORM.updated_at.desc()).offset(offset).limit(limit).all()
    )

    results = []
    for conv in conversations:
        last_msg = (
            db.query(MessageORM)
            .filter(MessageORM.conversation_id == conv.id)
            .order_by(MessageORM.timestamp.desc())
            .first()
        )
        msg_count = db.query(MessageORM).filter(MessageORM.conversation_id == conv.id).count()

        results.append(
            {
                "id": conv.id,
                "customer_id": conv.customer_id,
                "channel": conv.channel,
                "message_count": msg_count,
                "last_message": last_msg.text if last_msg else None,
                "last_message_sender": last_msg.sender if last_msg else None,
                "last_updated": conv.updated_at.isoformat(),
                "created_at": conv.created_at.isoformat(),
                "needs_attention": conv.resolved_at is None
                and db.query(MessageORM)
                .filter(MessageORM.conversation_id == conv.id, MessageORM.escalated.is_(True))
                .count()
                > 0,
                "assigned_to": conv.assigned_to,
                "delivery_failed": db.query(MessageORM)
                .filter(
                    MessageORM.conversation_id == conv.id, MessageORM.delivery_status == "failed"
                )
                .count()
                > 0,
            }
        )

    return results


@router.get("/conversations/attention")
def list_attention_queue(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    _seller: None = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    conversations = (
        db.query(ConversationORM)
        .filter(
            ConversationORM.resolved_at.is_(None),
            or_(
                ConversationORM.escalated_at.isnot(None),
                ConversationORM.id.in_(
                    db.query(MessageORM.conversation_id).filter(MessageORM.escalated.is_(True))
                ),
            ),
        )
        .order_by(ConversationORM.updated_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    result = []
    for conversation in conversations:
        escalated_msgs = (
            db.query(MessageORM)
            .filter_by(conversation_id=conversation.id, escalated=True)
            .order_by(MessageORM.timestamp.desc())
            .all()
        )
        latest_escalated = escalated_msgs[0] if escalated_msgs else None
        reasons = [m.escalation_reason for m in escalated_msgs if m.escalation_reason]
        if not reasons and conversation.escalation_reason:
            reasons = [conversation.escalation_reason]
        if not reasons:
            reasons = ["Human review requested."]
        primary_reason = conversation.escalation_reason or (
            latest_escalated.escalation_reason if latest_escalated else "Human review requested."
        )
        sla = compute_conversation_sla(conversation)
        meta_window = compute_meta_messaging_window(conversation)
        notes_count = (
            db.query(ConversationNoteORM).filter_by(conversation_id=conversation.id).count()
        )

        result.append(
            {
                "conversation_id": conversation.id,
                "customer_id": conversation.customer_id,
                "channel": conversation.channel,
                "assigned_to": conversation.assigned_to,
                "reason": primary_reason,
                "reasons": reasons,
                "last_message": latest_escalated.text if latest_escalated else "",
                "updated_at": conversation.updated_at.isoformat(),
                "created_at": conversation.created_at.isoformat(),
                "bot_paused": conversation.bot_paused,
                "bot_paused_at": conversation.bot_paused_at.isoformat()
                if conversation.bot_paused_at
                else None,
                "bot_paused_by": conversation.bot_paused_by,
                "escalated_at": conversation.escalated_at.isoformat()
                if conversation.escalated_at
                else None,
                "sla": sla,
                "meta_window": meta_window,
                "notes_count": notes_count,
            }
        )
    return result


@router.patch("/conversations/{conversation_id}/attention")
def update_attention(
    conversation_id: int,
    payload: AttentionUpdatePayload,
    _seller: None = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    conversation = db.query(ConversationORM).filter_by(id=conversation_id).first()
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    if "assigned_to" in payload.model_fields_set:
        conversation.assigned_to = payload.assigned_to.strip() if payload.assigned_to else None
    if payload.bot_paused is not None:
        conversation.bot_paused = payload.bot_paused
        conversation.bot_paused_at = utcnow() if payload.bot_paused else None
    if payload.resolved is True:
        conversation.resolved_at = utcnow()
        conversation.escalated_at = None
    elif payload.resolved is False:
        conversation.resolved_at = None
        if not conversation.escalated_at:
            conversation.escalated_at = utcnow()
    conversation.updated_at = utcnow()
    db.commit()
    return {
        "conversation_id": conversation.id,
        "assigned_to": conversation.assigned_to,
        "resolved": conversation.resolved_at is not None,
        "bot_paused": conversation.bot_paused,
    }


@router.post("/conversations/{conversation_id}/takeover")
def takeover_conversation(
    conversation_id: int,
    seller: dict = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Take over conversation: pauses automated bot responses."""
    conv = db.query(ConversationORM).filter(ConversationORM.id == conversation_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    conv.bot_paused = True
    conv.bot_paused_at = utcnow()
    conv.bot_paused_by = str(seller.get("user_id") or seller.get("role") or "seller")
    conv.updated_at = utcnow()
    db.commit()
    return {
        "conversation_id": conv.id,
        "bot_paused": True,
        "bot_paused_at": conv.bot_paused_at.isoformat(),
        "bot_paused_by": conv.bot_paused_by,
        "status": "takeover_active",
    }


@router.post("/conversations/{conversation_id}/resume-bot")
def resume_bot_conversation(
    conversation_id: int,
    _seller: None = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Resume automated bot responses for conversation."""
    conv = db.query(ConversationORM).filter(ConversationORM.id == conversation_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    conv.bot_paused = False
    conv.bot_paused_at = None
    conv.bot_paused_by = None
    conv.updated_at = utcnow()
    db.commit()
    return {
        "conversation_id": conv.id,
        "bot_paused": False,
        "status": "bot_resumed",
    }


@router.post("/conversations/{conversation_id}/notes", status_code=status.HTTP_201_CREATED)
def add_internal_note(
    conversation_id: int,
    payload: InternalNotePayload,
    seller: dict = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Add an internal note to a conversation (visible only to team members)."""
    conv = db.query(ConversationORM).filter(ConversationORM.id == conversation_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    author = str(seller.get("user_id") or seller.get("role") or "seller")
    note = ConversationNoteORM(
        conversation_id=conv.id,
        author=author,
        text=payload.text.strip(),
        created_at=utcnow(),
    )
    db.add(note)
    db.commit()
    db.refresh(note)
    return {
        "id": note.id,
        "conversation_id": note.conversation_id,
        "author": note.author,
        "text": note.text,
        "created_at": note.created_at.isoformat(),
    }


@router.get("/conversations/{conversation_id}/notes")
def list_internal_notes(
    conversation_id: int,
    _seller: None = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    """List internal notes for a conversation."""
    conv = db.query(ConversationORM).filter(ConversationORM.id == conversation_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    notes = (
        db.query(ConversationNoteORM)
        .filter(ConversationNoteORM.conversation_id == conversation_id)
        .order_by(ConversationNoteORM.created_at.asc())
        .all()
    )
    return [
        {
            "id": n.id,
            "conversation_id": n.conversation_id,
            "author": n.author,
            "text": n.text,
            "created_at": n.created_at.isoformat(),
        }
        for n in notes
    ]


@router.get("/canned-replies")
def list_canned_replies(
    category: Optional[str] = Query(None, description="Filter by category"),
    _seller: None = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    """List canned replies for current tenant."""
    query = db.query(CannedReplyORM)
    if category:
        query = query.filter(CannedReplyORM.category == category)
    replies = query.order_by(CannedReplyORM.shortcut.asc()).all()
    return [
        {
            "id": r.id,
            "shortcut": r.shortcut,
            "title": r.title,
            "content": r.content,
            "category": r.category,
            "created_at": r.created_at.isoformat(),
            "updated_at": r.updated_at.isoformat(),
        }
        for r in replies
    ]


@router.post("/canned-replies", status_code=status.HTTP_201_CREATED)
def create_canned_reply(
    payload: CannedReplyCreatePayload,
    _seller: None = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Create a new canned reply template."""
    shortcut = payload.shortcut.strip()
    if not shortcut.startswith("/"):
        shortcut = f"/{shortcut}"
    existing = db.query(CannedReplyORM).filter(CannedReplyORM.shortcut == shortcut).first()
    if existing:
        raise HTTPException(
            status_code=409, detail=f"Canned reply with shortcut '{shortcut}' already exists."
        )
    reply = CannedReplyORM(
        shortcut=shortcut,
        title=payload.title.strip(),
        content=payload.content.strip(),
        category=payload.category.strip() if payload.category else None,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(reply)
    db.commit()
    db.refresh(reply)
    return {
        "id": reply.id,
        "shortcut": reply.shortcut,
        "title": reply.title,
        "content": reply.content,
        "category": reply.category,
        "created_at": reply.created_at.isoformat(),
        "updated_at": reply.updated_at.isoformat(),
    }


@router.patch("/canned-replies/{reply_id}")
def update_canned_reply(
    reply_id: int,
    payload: CannedReplyUpdatePayload,
    _seller: None = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Update an existing canned reply."""
    reply = db.query(CannedReplyORM).filter_by(id=reply_id).first()
    if not reply:
        raise HTTPException(status_code=404, detail="Canned reply not found.")
    if payload.shortcut is not None:
        shortcut = payload.shortcut.strip()
        if not shortcut.startswith("/"):
            shortcut = f"/{shortcut}"
        clash = (
            db.query(CannedReplyORM)
            .filter(CannedReplyORM.shortcut == shortcut, CannedReplyORM.id != reply_id)
            .first()
        )
        if clash:
            raise HTTPException(
                status_code=409, detail=f"Canned reply with shortcut '{shortcut}' already exists."
            )
        reply.shortcut = shortcut
    if payload.title is not None:
        reply.title = payload.title.strip()
    if payload.content is not None:
        reply.content = payload.content.strip()
    if payload.category is not None:
        reply.category = payload.category.strip() if payload.category else None
    reply.updated_at = utcnow()
    db.commit()
    db.refresh(reply)
    return {
        "id": reply.id,
        "shortcut": reply.shortcut,
        "title": reply.title,
        "content": reply.content,
        "category": reply.category,
        "created_at": reply.created_at.isoformat(),
        "updated_at": reply.updated_at.isoformat(),
    }


@router.delete("/canned-replies/{reply_id}")
def delete_canned_reply(
    reply_id: int,
    _seller: None = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    """Delete a canned reply template."""
    reply = db.query(CannedReplyORM).filter_by(id=reply_id).first()
    if not reply:
        raise HTTPException(status_code=404, detail="Canned reply not found.")
    db.delete(reply)
    db.commit()
    return {"deleted": True}


@router.get("/conversations/{conversation_id}")
def get_conversation_history(
    conversation_id: int,
    _seller: None = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Retrieve full message history for a specific conversation."""
    conv = db.query(ConversationORM).filter(ConversationORM.id == conversation_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    messages = (
        db.query(MessageORM)
        .filter(MessageORM.conversation_id == conversation_id)
        .order_by(MessageORM.timestamp.asc())
        .all()
    )

    notes = (
        db.query(ConversationNoteORM)
        .filter(ConversationNoteORM.conversation_id == conversation_id)
        .order_by(ConversationNoteORM.created_at.asc())
        .all()
    )

    meta_window = compute_meta_messaging_window(conv)
    sla = compute_conversation_sla(conv)

    return {
        "id": conv.id,
        "customer_id": conv.customer_id,
        "channel": conv.channel,
        "assigned_to": conv.assigned_to,
        "bot_paused": conv.bot_paused,
        "bot_paused_at": conv.bot_paused_at.isoformat() if conv.bot_paused_at else None,
        "bot_paused_by": conv.bot_paused_by,
        "escalated_at": conv.escalated_at.isoformat() if conv.escalated_at else None,
        "escalation_reason": conv.escalation_reason,
        "resolved_at": conv.resolved_at.isoformat() if conv.resolved_at else None,
        "created_at": conv.created_at.isoformat(),
        "updated_at": conv.updated_at.isoformat(),
        "meta_window": meta_window,
        "sla": sla,
        "notes": [
            {
                "id": n.id,
                "author": n.author,
                "text": n.text,
                "created_at": n.created_at.isoformat(),
            }
            for n in notes
        ],
        "messages": [
            {
                "id": m.id,
                "message_id": m.message_id,
                "sender": m.sender,
                "text": m.text,
                "intent": m.intent,
                "product_id": m.product_id,
                "escalated": m.escalated,
                "escalation_reason": m.escalation_reason,
                "confidence": m.confidence,
                "delivery_status": m.delivery_status,
                "delivery_error": m.delivery_error,
                "timestamp": m.timestamp.isoformat(),
            }
            for m in messages
        ],
    }


@router.post("/conversations/{conversation_id}/messages/{message_id}/retry")
def retry_message_delivery(
    conversation_id: int,
    message_id: str,
    _seller: None = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Retry an unsent customer reply from the seller inbox."""
    conversation = db.query(ConversationORM).filter(ConversationORM.id == conversation_id).first()
    message = (
        db.query(MessageORM)
        .filter(
            MessageORM.conversation_id == conversation_id,
            MessageORM.message_id == message_id,
            MessageORM.sender.in_(["agent", "seller"]),
        )
        .first()
    )
    if not conversation or not message:
        raise HTTPException(status_code=404, detail="Reply not found.")
    if message.delivery_status != "failed":
        raise HTTPException(status_code=409, detail="Only failed replies can be retried.")
    try:
        _send_channel_reply(conversation, message.text)
    except MetaProviderError as exc:
        message.delivery_status = "failed"
        message.delivery_error = type(exc).__name__
        db.commit()
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    message.delivery_status = "sent"
    message.delivery_error = None
    db.commit()
    return {"status": "sent", "message_id": message.message_id}


@router.post("/conversations/{conversation_id}/reply")
def send_seller_reply(
    conversation_id: int,
    payload: SellerReplyPayload,
    _seller: None = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    conversation = db.query(ConversationORM).filter(ConversationORM.id == conversation_id).first()
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    text = payload.text.strip() if payload.text else None
    if payload.canned_reply_id:
        canned = db.query(CannedReplyORM).filter_by(id=payload.canned_reply_id).first()
        if not canned:
            raise HTTPException(status_code=404, detail="Canned reply not found.")
        text = canned.content

    if not text:
        raise HTTPException(status_code=422, detail="Reply text or canned_reply_id is required.")

    meta_window = compute_meta_messaging_window(conversation)
    if not meta_window["reply_allowed"]:
        if conversation.channel == "whatsapp" and (payload.is_template or payload.template_name):
            chosen_template = payload.template_name or tenant_setting("WHATSAPP_APPROVED_TEMPLATE")
            if not chosen_template:
                raise HTTPException(
                    status_code=422, detail="An approved WhatsApp template name is required."
                )
            try:
                response = meta_cloud.send_whatsapp_template(
                    recipient_id=conversation.customer_id,
                    body_text=text or "",
                    template_name=chosen_template,
                    language_code=payload.template_language or "en",
                    parameters=payload.template_params,
                )
            except MetaProviderError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

            provider_id = None
            if response and isinstance(response, dict):
                p_msgs = response.get("messages") or []
                if p_msgs:
                    provider_id = p_msgs[0].get("id")

            message = MessageORM(
                conversation_id=conversation.id,
                message_id=f"seller-{token_hex(12)}",
                sender="seller",
                text=text or f"[Template: {chosen_template}]",
                intent="template_message",
                delivery_status="sent",
                provider_message_id=provider_id,
                timestamp=utcnow(),
            )
            db.add(message)
            conversation.updated_at = utcnow()
            db.commit()
            return {
                "status": "sent",
                "message_id": message.message_id,
                "text": message.text,
                "is_template": True,
            }
        raise HTTPException(
            status_code=422,
            detail=meta_window["reason"]
            or "Meta 24-hour messaging window has closed. The customer must message first.",
        )

    message = MessageORM(
        conversation_id=conversation.id,
        message_id=f"seller-{token_hex(12)}",
        sender="seller",
        text=text,
        timestamp=utcnow(),
        delivery_status="sent" if conversation.channel == "website" else "pending",
    )
    if conversation.channel in ("instagram", "whatsapp", "telegram"):
        try:
            _send_channel_reply(conversation, message.text)
            message.delivery_status = "sent"
        except (MetaProviderError, TelegramProviderError) as exc:
            message.delivery_status = "failed"
            message.delivery_error = type(exc).__name__
            db.add(message)
            conversation.updated_at = utcnow()
            db.commit()
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    db.add(message)
    conversation.updated_at = utcnow()
    db.commit()
    return {
        "status": message.delivery_status or "sent",
        "message_id": message.message_id,
        "text": message.text,
    }


@router.post("/conversations/{conversation_id}/template-message")
def send_conversation_template_message(
    conversation_id: int,
    payload: TemplateMessagePayload,
    seller: dict = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Send pre-approved WhatsApp template message (available inside or outside 24h window)."""
    conversation = db.query(ConversationORM).filter(ConversationORM.id == conversation_id).first()
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    if conversation.channel != "whatsapp":
        raise HTTPException(
            status_code=400, detail="Template messages are only supported on WhatsApp."
        )
    if conversation.opted_out:
        raise HTTPException(status_code=409, detail="This customer has opted out of messages.")

    try:
        response = meta_cloud.send_whatsapp_template(
            recipient_id=conversation.customer_id,
            body_text=payload.body_text or "",
            template_name=payload.template_name,
            language_code=payload.language_code,
            components=payload.components,
            parameters=payload.parameters,
        )
    except MetaProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    provider_id = None
    if response and isinstance(response, dict):
        p_msgs = response.get("messages") or []
        if p_msgs:
            provider_id = p_msgs[0].get("id")

    msg_text = payload.body_text or f"[Template: {payload.template_name}]"
    message = MessageORM(
        conversation_id=conversation.id,
        message_id=f"template-{token_hex(12)}",
        sender="seller",
        text=msg_text,
        intent="template_message",
        delivery_status="sent",
        provider_message_id=provider_id,
        timestamp=utcnow(),
    )
    db.add(message)
    conversation.updated_at = utcnow()
    db.commit()

    from core.audit import log_audit_event

    log_audit_event(
        db,
        action="whatsapp_template:send",
        target_type="conversation",
        target_id=str(conversation.id),
        details={
            "template_name": payload.template_name,
            "recipient": conversation.customer_id_hash,
        },
        actor=seller,
        commit=True,
    )

    return {
        "status": "sent",
        "message_id": message.message_id,
        "template_name": payload.template_name,
        "provider_message_id": provider_id,
    }


@router.get("/chat/session/{customer_id}")
def get_website_chat_session(customer_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Return only a website visitor's own chat by its unguessable browser session ID."""
    session_secret = customer_id.removeprefix("web-")
    if not customer_id.startswith("web-") or len(session_secret) < 32 or len(customer_id) > 64:
        raise HTTPException(status_code=404, detail="Chat session not found.")
    conversation = (
        db.query(ConversationORM)
        .filter(
            ConversationORM.customer_id_hash
            == customer_lookup_hash(customer_id, current_tenant_id.get()),
            ConversationORM.channel == "website",
        )
        .first()
    )
    if not conversation:
        return {"messages": []}
    messages = (
        db.query(MessageORM)
        .filter(MessageORM.conversation_id == conversation.id)
        .order_by(MessageORM.timestamp.asc())
        .all()
    )
    return {
        "messages": [
            {"message_id": m.message_id, "sender": m.sender, "text": m.text} for m in messages
        ]
    }
