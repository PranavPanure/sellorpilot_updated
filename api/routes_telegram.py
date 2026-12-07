"""Telegram Bot API integration and webhook endpoints.

Features:
- Per-tenant connection validating BotFather token with getMe
- Secure per-tenant webhook registration with setWebhook and secret_token
- Encrypted credential storage (never logged)
- Inbound secret verification, tenant-scoped update_id deduplication, and group ignoring
- /start deep-link product routing (t.me/<bot>?start=<product_id>)
- Button presses (callback_query) as structured inputs skipping LLM interpretation
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
import secrets
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from agents.inventory.factory import get_inventory_service_for_tenant
from api.routes_chat import process_incoming_message
from core.channels import TelegramProviderError, get_channel
from core.config import settings
from core.notifications import notify_new_escalation
from core.schemas import IncomingMessage
from core.security import require_owner_access, require_seller_access
from core.tenants import (
    activate_tenant,
    current_tenant_settings,
    decrypt_tenant_settings,
    encrypt_tenant_settings,
    invalidate_tenant_settings_cache,
    tenant_setting,
)
from core.time import utcnow
from db.agent_models import WebhookOutboxORM
from db.base import get_db
from db.conversation_models import ConversationORM, MessageORM
from db.inventory_models import ProductORM, ProductVariantORM
from db.pii import customer_lookup_hash
from db.tenant_models import TenantORM

logger = logging.getLogger(__name__)

router = APIRouter(tags=["telegram"])


class TelegramConnectPayload(BaseModel):
    bot_token: str = Field(
        min_length=10, max_length=128, description="Bot token provided by @BotFather"
    )


def _get_telegram_channel():
    return get_channel("telegram")


def _is_public_https_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        hostname = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if parsed.scheme.lower() != "https" or not hostname:
        return False
    if hostname == "localhost" or hostname.endswith(".localhost") or hostname.endswith(".local"):
        return False
    try:
        if ipaddress.ip_address(hostname).is_loopback:
            return False
    except ValueError:
        pass
    return True


@router.post("/channels/telegram/connect")
def connect_telegram_bot(
    payload: TelegramConnectPayload,
    seller: dict[str, Any] = Depends(require_owner_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Validate seller's BotFather token, register per-tenant webhook, and store encrypted."""
    import httpx

    bot_token = payload.bot_token.strip()
    tenant_id = str(seller["tenant_id"])

    with activate_tenant(db, tenant_id):
        if not _is_public_https_url(settings.API_BASE_URL):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Telegram requires a publicly reachable HTTPS API_BASE_URL. "
                    "Use ngrok or cloudflared to create a temporary HTTPS tunnel."
                ),
            )
        tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
        if not tenant:
            raise HTTPException(status_code=404, detail="Tenant not found.")

        # 1. Validate token with getMe
        try:
            me_resp = httpx.get(f"https://api.telegram.org/bot{bot_token}/getMe", timeout=12)
            me_data = me_resp.json() if me_resp.status_code == 200 else {}
        except Exception as exc:
            raise HTTPException(
                status_code=400, detail="Could not reach Telegram API to verify bot token."
            ) from exc

        if not me_data.get("ok"):
            raise HTTPException(
                status_code=400,
                detail="Invalid Telegram bot token. Verification with getMe failed.",
            )

        bot_info = me_data.get("result", {})
        bot_username = bot_info.get("username")
        bot_id = bot_info.get("id")
        bot_name = bot_info.get("first_name", "")

        # 2. Generate random secret_token for webhook verification
        secret_token = secrets.token_hex(24)
        base_url = settings.API_BASE_URL.rstrip("/")
        webhook_url = f"{base_url}/webhooks/telegram/{tenant.id}"

        # 3. Register webhook with Telegram
        try:
            set_resp = httpx.post(
                f"https://api.telegram.org/bot{bot_token}/setWebhook",
                json={
                    "url": webhook_url,
                    "secret_token": secret_token,
                    "allowed_updates": ["message", "callback_query"],
                },
                timeout=12,
            )
            set_data = set_resp.json() if set_resp.status_code == 200 else {}
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail="Failed to connect to Telegram setWebhook."
            ) from exc

        if not set_data.get("ok"):
            desc = set_data.get("description", "Unknown error")
            raise HTTPException(status_code=502, detail=f"Telegram setWebhook failed: {desc}")

        # 4. Store token encrypted; NEVER log raw tokens
        if not settings.TENANT_ENCRYPTION_KEY:
            raise HTTPException(status_code=503, detail="Tenant encryption key is not configured.")

        values = (
            decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
        )
        values["TELEGRAM_BOT_TOKEN"] = bot_token
        values["TELEGRAM_BOT_USERNAME"] = bot_username
        values["TELEGRAM_SECRET_TOKEN"] = secret_token
        tenant.encrypted_settings = encrypt_tenant_settings(values)
        db.commit()
        invalidate_tenant_settings_cache(tenant_id)

        logger.info(
            "Telegram bot @%s connected for tenant %s (webhook: %s)",
            bot_username,
            tenant.id,
            webhook_url,
        )

        return {
            "status": "connected",
            "bot_username": bot_username,
            "bot_id": bot_id,
            "bot_name": bot_name,
            "webhook_url": webhook_url,
        }


@router.get("/channels/telegram/status")
def get_telegram_status(
    seller: dict[str, Any] = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Retrieve connected Telegram bot username and webhook status."""
    import httpx

    tenant_id = str(seller["tenant_id"])

    with activate_tenant(db, tenant_id):
        tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
        if not tenant:
            raise HTTPException(status_code=404, detail="Tenant not found.")

        values = (
            decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
        )
        token_configured = bool(values.get("TELEGRAM_BOT_TOKEN"))
        bot_token = values.get("TELEGRAM_BOT_TOKEN")
        username = values.get("TELEGRAM_BOT_USERNAME")
        base_url = settings.API_BASE_URL.rstrip("/")
        webhook_url = f"{base_url}/webhooks/telegram/{tenant_id}" if token_configured else None
        remote_url = None
        pending_update_count = None
        last_error_message = None
        if bot_token:
            try:
                response = httpx.get(
                    f"https://api.telegram.org/bot{bot_token}/getWebhookInfo",
                    timeout=10,
                )
                response.raise_for_status()
                data = response.json()
                if data.get("ok"):
                    info = data.get("result") or {}
                    remote_url = info.get("url")
                    pending_update_count = info.get("pending_update_count")
                    last_error_message = info.get("last_error_message")
                else:
                    last_error_message = (
                        data.get("description")
                        or "Telegram could not retrieve webhook information."
                    )
            except (httpx.HTTPError, ValueError):
                logger.warning(
                    "Could not retrieve Telegram webhook information for tenant %s.", tenant_id
                )
                last_error_message = "Could not retrieve Telegram webhook information."

        return {
            "connected": token_configured,
            "bot_username": username,
            "webhook_url": webhook_url,
            "url": remote_url,
            "pending_update_count": pending_update_count,
            "last_error_message": last_error_message,
            "supports_buttons": True,
        }


@router.post("/channels/telegram/reconnect")
def reconnect_telegram_bot(
    seller: dict[str, Any] = Depends(require_owner_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Re-register the saved Telegram bot webhook without requiring the token again."""
    import httpx

    tenant_id = str(seller["tenant_id"])
    with activate_tenant(db, tenant_id):
        tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
        if not tenant:
            raise HTTPException(status_code=404, detail="Tenant not found.")
        values = (
            decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
        )
        bot_token = values.get("TELEGRAM_BOT_TOKEN")
        secret_token = values.get("TELEGRAM_SECRET_TOKEN")
        if not bot_token or not secret_token:
            raise HTTPException(
                status_code=409, detail="Connect a Telegram bot before reconnecting."
            )
        if not _is_public_https_url(settings.API_BASE_URL):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Telegram requires a publicly reachable HTTPS API_BASE_URL. "
                    "Use ngrok or cloudflared to create a temporary HTTPS tunnel."
                ),
            )
        webhook_url = f"{settings.API_BASE_URL.rstrip('/')}/webhooks/telegram/{tenant_id}"
        try:
            response = httpx.post(
                f"https://api.telegram.org/bot{bot_token}/setWebhook",
                json={
                    "url": webhook_url,
                    "secret_token": secret_token,
                    "allowed_updates": ["message", "callback_query"],
                },
                timeout=12,
            )
            data = response.json() if response.status_code == 200 else {}
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(
                status_code=502, detail="Failed to reconnect Telegram webhook."
            ) from exc
        if not data.get("ok"):
            raise HTTPException(
                status_code=502,
                detail=f"Telegram setWebhook failed: {data.get('description', 'Unknown error')}",
            )
        return {"status": "connected", "webhook_url": webhook_url}


@router.post("/channels/telegram/seller-link")
def create_seller_telegram_link(
    seller: dict[str, Any] = Depends(require_owner_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Create a one-time command that pairs a seller's private Telegram chat."""
    tenant_id = str(seller["tenant_id"])
    with activate_tenant(db, tenant_id):
        tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
        if not tenant:
            raise HTTPException(status_code=404, detail="Tenant not found.")
        values = (
            decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
        )
        if not values.get("TELEGRAM_BOT_TOKEN"):
            raise HTTPException(
                status_code=409,
                detail="Connect a Telegram bot before linking seller notifications.",
            )
        code = secrets.token_hex(5).upper()
        expires_at = (utcnow() + timedelta(minutes=10)).isoformat()
        values["SELLER_TELEGRAM_LINK_CODE_HASH"] = hashlib.sha256(code.encode()).hexdigest()
        values["SELLER_TELEGRAM_LINK_EXPIRES_AT"] = expires_at
        tenant.encrypted_settings = encrypt_tenant_settings(values)
        db.commit()
        invalidate_tenant_settings_cache(tenant_id)
        return {
            "code": code,
            "command": f"/link {code}",
            "expires_at": expires_at,
            "expires_in_seconds": 600,
        }


@router.delete("/channels/telegram/disconnect")
def disconnect_telegram_bot(
    seller: dict[str, Any] = Depends(require_owner_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Disconnect Telegram bot, delete remote webhook, and remove encrypted credentials."""
    import httpx

    tenant_id = str(seller["tenant_id"])

    with activate_tenant(db, tenant_id):
        tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
        if not tenant:
            raise HTTPException(status_code=404, detail="Tenant not found.")

        values = (
            decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
        )
        bot_token = values.get("TELEGRAM_BOT_TOKEN")
        if bot_token:
            try:
                httpx.post(f"https://api.telegram.org/bot{bot_token}/deleteWebhook", timeout=10)
            except Exception:
                logger.warning("Could not delete Telegram webhook during disconnect.")

        values.pop("TELEGRAM_BOT_TOKEN", None)
        values.pop("TELEGRAM_BOT_USERNAME", None)
        values.pop("TELEGRAM_SECRET_TOKEN", None)
        tenant.encrypted_settings = encrypt_tenant_settings(values)
        db.commit()
        invalidate_tenant_settings_cache(tenant_id)

        return {"disconnected": True}


def _handle_seller_link_command(
    text: str,
    chat_id: str,
    tenant_id: str,
    tenant: TenantORM | None,
    db: Session,
    channel: Any,
) -> dict[str, Any]:
    """Consume an expiring pairing code without exposing it in tenant settings."""
    values = (
        decrypt_tenant_settings(tenant.encrypted_settings)
        if tenant and tenant.encrypted_settings
        else {}
    )
    if values.get("SELLER_TELEGRAM_CHAT_ID") == chat_id:
        channel.send_text(chat_id, "This Telegram chat is already linked for seller notifications.")
        return {"ok": True, "seller_linked": True}

    parts = text.strip().split(maxsplit=1)
    code = parts[1].strip() if len(parts) == 2 else ""
    expected_hash = str(values.get("SELLER_TELEGRAM_LINK_CODE_HASH") or "")
    supplied_hash = (
        hashlib.sha256(code.encode()).hexdigest() if re.fullmatch(r"[A-Fa-f0-9]{10}", code) else ""
    )
    expires_at = values.get("SELLER_TELEGRAM_LINK_EXPIRES_AT")
    try:
        valid_expiry = bool(expires_at) and utcnow() < datetime.fromisoformat(expires_at)
    except (TypeError, ValueError):
        valid_expiry = False
    if (
        not expected_hash
        or not supplied_hash
        or not secrets.compare_digest(supplied_hash, expected_hash)
        or not valid_expiry
    ):
        channel.send_text(
            chat_id,
            "That seller link code is invalid or expired. Generate a new code in SellerPilot.",
        )
        return {"ok": True, "seller_linked": False}
    if not tenant:
        channel.send_text(chat_id, "This store is not available for seller linking.")
        return {"ok": True, "seller_linked": False}

    values["SELLER_TELEGRAM_CHAT_ID"] = chat_id
    values.pop("SELLER_TELEGRAM_LINK_CODE_HASH", None)
    values.pop("SELLER_TELEGRAM_LINK_EXPIRES_AT", None)
    tenant.encrypted_settings = encrypt_tenant_settings(values)
    db.commit()
    invalidate_tenant_settings_cache(tenant_id)
    current_tenant_settings.set(values)
    channel.send_text(chat_id, "Seller Telegram notifications are now linked to this chat.")
    return {"ok": True, "seller_linked": True}


def handle_telegram_callback(
    callback_query: dict[str, Any],
    tenant_id: str,
    db: Session,
) -> dict[str, Any]:
    """Process inline keyboard button press skipping LLM and updating state directly."""
    cq_id = str(callback_query.get("id", ""))
    message_obj = callback_query.get("message", {})
    chat_obj = message_obj.get("chat", {})

    # Reject non-private chats
    if chat_obj.get("type") in ("group", "supergroup", "channel"):
        return {"ok": True, "ignored": "group_chat"}

    from_user = callback_query.get("from", {})
    from_id = str(from_user.get("id", ""))
    chat_id = str(chat_obj.get("id") or from_id)

    channel = _get_telegram_channel()

    # Reject mismatched or unauthorized sender in private chats
    if from_id and chat_obj.get("id") and from_id != str(chat_obj.get("id")):
        channel.answer_callback_query(cq_id, "Unauthorized")
        return {"ok": True, "ignored": "unauthorized_user"}

    # Atomic callback deduplication by callback_query.id per tenant
    outbox_entry = None
    if cq_id:
        cq_key = f"telegram_cq:{tenant_id}:{cq_id}"
        outbox_entry = WebhookOutboxORM(
            event_key=cq_key,
            event_type="telegram_callback",
            payload=json.dumps({"cq_id": cq_id, "data": callback_query.get("data")}),
            status="pending",
        )
        db.add(outbox_entry)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            channel.answer_callback_query(cq_id, "Already recorded")
            return {"ok": True, "duplicate": True}

    data = str(callback_query.get("data", ""))
    channel.answer_callback_query(cq_id, "Choice recorded")

    customer_hash = customer_lookup_hash(chat_id, tenant_id)
    conv = (
        db.query(ConversationORM)
        .filter_by(
            tenant_id=tenant_id,
            customer_id_hash=customer_hash,
            channel="telegram",
        )
        .first()
    )

    if not conv:
        conv = ConversationORM(
            tenant_id=tenant_id,
            customer_id=chat_id,
            channel="telegram",
            state={},
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(conv)
        db.flush()
    if conv.bot_paused and data != "escalate_human":
        reply_text = (
            "Our automated assistant is temporarily paused. Our team will assist you shortly."
        )
        channel.send_text(chat_id, reply_text)
        return {"ok": True, "bot_paused": True, "reply": reply_text}

    state = dict(conv.state) if conv.state else {}
    reply_text = ""
    buttons: list[dict[str, str]] = []
    cq_hash = hashlib.sha256(f"{tenant_id}|telegram|{chat_id}|cq-{cq_id}".encode()).hexdigest()[:24]

    if data.startswith("size:"):
        selected_size = data.removeprefix("size:").strip()
        active_id = state.get("active_product_id")
        product = db.query(ProductORM).filter_by(id=active_id).first() if active_id else None
        if not product or not product.is_active:
            reply_text = "Please select a product from our catalog before choosing a size."
            buttons = [{"text": "Talk to a person", "callback_data": "escalate_human"}]
        elif product.sizes and selected_size not in product.sizes:
            avail = ", ".join(product.sizes)
            reply_text = f"Size {selected_size} is not available for {product.name}. Available sizes: {avail}."
            buttons = [{"text": f"Size {s}", "callback_data": f"size:{s}"} for s in product.sizes]
            buttons.append({"text": "Talk to a person", "callback_data": "escalate_human"})
        else:
            state["size"] = selected_size
            state["pending_question"] = "confirm_order"
            reply_text = (
                f"You chose size {selected_size} for {product.name}. "
                "Would you like to confirm this order?"
            )
            buttons = [
                {"text": "Confirm order", "callback_data": "confirm_order"},
                {"text": "Talk to a person", "callback_data": "escalate_human"},
            ]
    elif data == "confirm_order":
        active_id = state.get("active_product_id")
        product = db.query(ProductORM).filter_by(id=active_id).first() if active_id else None
        if not product or not product.is_active:
            reply_text = (
                "No active product selected. Please choose a product from our collection first."
            )
            buttons = [{"text": "Talk to a person", "callback_data": "escalate_human"}]
        elif product.sizes and not state.get("size"):
            reply_text = f"Please select an available size for {product.name} first:"
            buttons = [{"text": f"Size {s}", "callback_data": f"size:{s}"} for s in product.sizes]
            buttons.append({"text": "Talk to a person", "callback_data": "escalate_human"})
        elif state.get("checkout_step") in {"need_name", "need_phone", "need_address", "need_pin"}:
            step = str(state.get("checkout_step") or "")
            step_prompts: dict[str, str] = {
                "need_name": "What is your full name?",
                "need_phone": "What is your 10-digit mobile number?",
                "need_address": "What is your complete delivery address?",
                "need_pin": "What is your 6-digit delivery PIN code?",
            }
            reply_text = f"We are already processing your order! {step_prompts.get(step, '')}"
            buttons = [{"text": "Talk to a person", "callback_data": "escalate_human"}]
        elif state.get("checkout_step") in {"ready_to_create_order", "awaiting_payment"}:
            order_id = state.get("active_order_id")
            reply_text = f"Your order ({order_id}) has already been confirmed! Complete payment or let us know if you need assistance."
            buttons = [{"text": "Talk to a person", "callback_data": "escalate_human"}]
        else:
            inventory = get_inventory_service_for_tenant(tenant_id, db=db)
            selected_size = state.get("size")
            stock = (
                inventory.get_stock(product.id, size=selected_size)
                if selected_size
                else inventory.get_stock(product.id)
            )
            if stock is None and selected_size:
                stock = inventory.get_stock(product.id)
            if stock is not None and not stock.in_stock:
                reply_text = f"Sorry, {product.name} is currently out of stock."
                buttons = [{"text": "Talk to a person", "callback_data": "escalate_human"}]
            else:
                state["checkout_step"] = "need_name"
                state["pending_question"] = "checkout_name"
                reply_text = f"Great! Let's get your order placed for {product.name}. What is your full name?"
                buttons = [
                    {"text": "Talk to a person", "callback_data": "escalate_human"},
                ]
    elif data == "escalate_human":
        conv.resolved_at = None
        conv.escalated_at = utcnow()
        conv.escalation_reason = "Customer requested human supervisor via Telegram button"
        escalation_key = f"escalation:tg-cq-{cq_hash}"
        if not db.query(WebhookOutboxORM).filter_by(event_key=escalation_key).first():
            db.add(
                WebhookOutboxORM(
                    event_key=escalation_key,
                    event_type="seller_escalation",
                    payload=json.dumps(
                        {
                            "conversation_id": conv.id,
                            "message_id": f"cq-{cq_hash}",
                            "reason": conv.escalation_reason,
                        }
                    ),
                )
            )
        try:
            notify_new_escalation(
                conversation_id=conv.id,
                customer_id=chat_id,
                channel="telegram",
                reason=conv.escalation_reason,
            )
        except Exception:
            logger.warning(
                "Direct seller escalation notification failed; worker will retry from outbox."
            )
        reply_text = (
            "I've flagged this conversation for our team. A person will reply to you here shortly."
        )
        buttons = []
    else:
        reply_text = f"Option '{data}' recorded. How else can I help?"
        buttons = []

    conv.state = state
    conv.updated_at = utcnow()
    conv.last_customer_message_at = utcnow()

    # Save customer button press message and bot reply with unique scoped message IDs
    customer_message_id = f"msg-tg-cq-{cq_hash}"
    if not db.query(MessageORM).filter_by(message_id=customer_message_id).first():
        db.add(
            MessageORM(
                conversation_id=conv.id,
                message_id=customer_message_id,
                sender="customer",
                text=f"[Selected: {data}]",
                timestamp=utcnow(),
                confidence=1.0,
            )
        )
    reply_message_id = f"reply-tg-cq-{cq_hash}"
    agent_msg = db.query(MessageORM).filter_by(message_id=reply_message_id).first()
    if not agent_msg:
        agent_msg = MessageORM(
            conversation_id=conv.id,
            message_id=reply_message_id,
            sender="agent",
            text=reply_text,
            timestamp=utcnow(),
            confidence=1.0,
            delivery_status="pending",
        )
    else:
        agent_msg.text = reply_text
        agent_msg.delivery_status = "pending"
        agent_msg.delivery_error = None
    db.add(agent_msg)
    db.commit()

    # Deliver reply to customer via Telegram bot
    try:
        if buttons:
            channel.send_buttons(chat_id, reply_text, buttons)
        else:
            channel.send_text(chat_id, reply_text)
    except TelegramProviderError as exc:
        logger.warning("Failed to send Telegram callback response: %s", exc)
        agent_msg.delivery_status = "failed"
        agent_msg.delivery_error = type(exc).__name__
        if outbox_entry:
            outbox_entry.status = "failed"
            outbox_entry.last_error = type(exc).__name__
        db.commit()
        raise

    agent_msg.delivery_status = "sent"
    if outbox_entry:
        outbox_entry.status = "processed"
        outbox_entry.last_error = None
    db.commit()
    return {"ok": True, "callback_handled": True, "reply": reply_text}


def _telegram_update_event_key(tenant_id: str, update_id: Any) -> str:
    return f"telegram:{tenant_id}:{update_id}"


def release_telegram_update_dedupe(
    db: Session,
    tenant_id: str,
    update_id: Any,
    payload: dict[str, Any] | None = None,
) -> None:
    """Release a failed update's claim so Telegram can safely deliver it again."""
    db.rollback()
    if update_id is not None:
        db.query(WebhookOutboxORM).filter_by(
            event_key=_telegram_update_event_key(tenant_id, update_id)
        ).delete(synchronize_session=False)
    callback_id = (payload or {}).get("callback_query", {}).get("id")
    if callback_id:
        db.query(WebhookOutboxORM).filter_by(
            event_key=f"telegram_cq:{tenant_id}:{callback_id}"
        ).delete(synchronize_session=False)
    db.commit()


def _resolve_deep_link_product(db: Session, payload: str) -> ProductORM | None:
    product = (
        db.query(ProductORM)
        .filter(
            ProductORM.is_active.is_(True),
            ProductORM.id == payload,
        )
        .first()
    )
    if product:
        return product

    exact_sku_rows = (
        db.query(ProductVariantORM)
        .join(ProductORM)
        .filter(
            ProductORM.is_active.is_(True),
            ProductVariantORM.sku == payload,
        )
        .all()
    )
    exact_sku_product_ids = {variant.product_id for variant in exact_sku_rows}
    if len(exact_sku_product_ids) == 1:
        return (
            db.query(ProductORM)
            .filter(
                ProductORM.id == next(iter(exact_sku_product_ids)),
                ProductORM.is_active.is_(True),
            )
            .first()
        )
    if exact_sku_product_ids:
        return None

    escaped = payload.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"
    partial_matches = (
        db.query(ProductORM)
        .outerjoin(ProductVariantORM, ProductVariantORM.product_id == ProductORM.id)
        .filter(
            ProductORM.is_active.is_(True),
            or_(
                ProductORM.id.ilike(pattern, escape="\\"),
                ProductVariantORM.sku.ilike(pattern, escape="\\"),
            ),
        )
        .distinct()
        .all()
    )
    return partial_matches[0] if len(partial_matches) == 1 else None


def _waiting_for_phone(db: Session, tenant_id: str, chat_id: str) -> bool:
    customer_hash = customer_lookup_hash(chat_id, tenant_id)
    conversation = (
        db.query(ConversationORM)
        .filter_by(
            customer_id_hash=customer_hash,
            channel="telegram",
        )
        .first()
    )
    state = conversation.state if conversation and conversation.state else {}
    return (
        state.get("checkout_step") == "need_phone"
        or state.get("pending_question") == "checkout_phone"
    )


def _telegram_request(tenant_id: str, app: Any) -> Request:
    path = f"/webhooks/telegram/{tenant_id}"
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [],
            "server": ("sellerpilot", 443),
            "client": ("telegram-worker", 0),
            "app": app,
        }
    )


def _save_and_send_start_response(
    db: Session,
    channel: Any,
    conversation: ConversationORM,
    tenant_id: str,
    chat_id: str,
    message_id: str,
    customer_text: str,
    reply_text: str,
    buttons: list[dict[str, str]],
) -> None:
    start_hash = hashlib.sha256(
        f"{tenant_id}|telegram|{chat_id}|{message_id}".encode()
    ).hexdigest()[:24]
    customer_message_id = f"msg-tg-{start_hash}"
    if not db.query(MessageORM).filter_by(message_id=customer_message_id).first():
        db.add(
            MessageORM(
                conversation_id=conversation.id,
                message_id=customer_message_id,
                sender="customer",
                text=customer_text,
                timestamp=utcnow(),
            )
        )

    reply_message_id = f"reply-tg-{start_hash}"
    reply_record = db.query(MessageORM).filter_by(message_id=reply_message_id).first()
    if not reply_record:
        reply_record = MessageORM(
            conversation_id=conversation.id,
            message_id=reply_message_id,
            sender="agent",
            text=reply_text,
            timestamp=utcnow(),
            delivery_status="pending",
        )
    else:
        reply_record.text = reply_text
        reply_record.delivery_status = "pending"
        reply_record.delivery_error = None
    db.add(reply_record)
    db.commit()
    try:
        channel.send_buttons(chat_id, reply_text, buttons)
    except TelegramProviderError as exc:
        logger.warning("Could not deliver Telegram /start response: %s", exc)
        reply_record.delivery_status = "failed"
        reply_record.delivery_error = type(exc).__name__
        db.commit()
        raise
    reply_record.delivery_status = "sent"
    db.commit()


def process_telegram_update(
    payload: dict[str, Any],
    tenant_id: str,
    db: Session,
    *,
    request: Request | None = None,
    app: Any = None,
) -> dict[str, Any]:
    """Process both inline and queued Telegram updates through the same path."""
    if "edited_message" in payload:
        return {"ok": True, "ignored": "edited_message"}
    if "callback_query" in payload:
        return handle_telegram_callback(payload["callback_query"], tenant_id, db)

    message_obj = payload.get("message")
    if not message_obj:
        return {"ok": True, "ignored": "unsupported_event"}
    chat = message_obj.get("chat", {})
    if chat.get("type") in ("group", "supergroup", "channel"):
        return {"ok": True, "ignored": "group_chat"}

    chat_id = str(chat.get("id") or "")
    msg_id = str(message_obj.get("message_id") or "")
    if not chat_id or not msg_id:
        return {"ok": True, "ignored": "missing_chat_or_message_id"}

    text = str(message_obj.get("text") or message_obj.get("caption") or "").strip()
    has_media = any(
        message_obj.get(key) for key in ("photo", "document", "voice", "video", "sticker")
    )
    if not text and has_media:
        text = "[media]"
    contact = message_obj.get("contact") or {}
    contact_phone = str(contact.get("phone_number") or "").strip()
    waiting_for_phone = _waiting_for_phone(db, tenant_id, chat_id)
    if contact_phone and waiting_for_phone:
        text = contact_phone
    if not text:
        return {"ok": True, "ignored": "empty_text"}

    channel = _get_telegram_channel()
    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    tenant_name = tenant.name if tenant else "our store"

    if text.split(maxsplit=1)[0].split("@", 1)[0] == "/link":
        return _handle_seller_link_command(text, chat_id, tenant_id, tenant, db, channel)

    if text.startswith("/start"):
        product_payload = text.removeprefix("/start").strip()
        customer_hash = customer_lookup_hash(chat_id, tenant_id)
        conversation = (
            db.query(ConversationORM)
            .filter_by(
                customer_id_hash=customer_hash,
                channel="telegram",
            )
            .first()
        )
        if not conversation:
            conversation = ConversationORM(
                customer_id=chat_id,
                channel="telegram",
                state={},
                created_at=utcnow(),
                updated_at=utcnow(),
            )
            db.add(conversation)
            db.flush()

        state = dict(conversation.state) if conversation.state else {}
        product = _resolve_deep_link_product(db, product_payload) if product_payload else None
        if product:
            state["active_product_id"] = product.id
            state["pending_question"] = "offer_buy"
            conversation.state = state
            conversation.updated_at = utcnow()
            conversation.last_customer_message_at = utcnow()
            reply_text = (
                f"✨ Welcome to {tenant_name}!\n\n"
                f"{product.name}\n"
                f"Category: {product.category}\n"
                f"Price: ₹{product.price:,.2f}\n\n"
                f"{product.description}\n\n"
                "Tap a size below or confirm to get started:"
            )
            buttons = [
                {"text": f"Size {size}", "callback_data": f"size:{size}"}
                for size in (product.sizes or [])
            ]
            buttons.extend(
                [
                    {"text": "Confirm order", "callback_data": "confirm_order"},
                    {"text": "Talk to a person", "callback_data": "escalate_human"},
                ]
            )
            _save_and_send_start_response(
                db, channel, conversation, tenant_id, chat_id, msg_id, text, reply_text, buttons
            )
            return {"ok": True, "started_product": product.id}

        reply_text = (
            f"Welcome to {tenant_name}! 👋\n\n"
            "I can help you browse products, check sizes, and place orders directly in chat. "
            "What are you looking for today?"
        )
        buttons = [{"text": "Talk to a person", "callback_data": "escalate_human"}]
        conversation.last_customer_message_at = utcnow()
        conversation.updated_at = utcnow()
        _save_and_send_start_response(
            db, channel, conversation, tenant_id, chat_id, msg_id, text, reply_text, buttons
        )
        return {"ok": True, "started": True}

    inbound = IncomingMessage(
        message_id=f"tg-{msg_id}",
        customer_id=chat_id,
        channel="telegram",
        text=text,
        has_media=has_media,
        timestamp=utcnow(),
    )
    request = request or _telegram_request(tenant_id, app)
    result = process_incoming_message(inbound, request, db)
    if result.get("reply_message_id"):
        reply_record = db.query(MessageORM).filter_by(message_id=result["reply_message_id"]).first()
        if reply_record and reply_record.text:
            try:
                action = result.get("action") or {}
                state = action.get("conversation_state") or {}
                if not state and result.get("conversation_id"):
                    conversation = (
                        db.query(ConversationORM).filter_by(id=result["conversation_id"]).first()
                    )
                    state = conversation.state if conversation and conversation.state else {}
                checkout_step = state.get("checkout_step")
                if checkout_step == "need_phone":
                    channel.send_contact_request(chat_id, reply_record.text)
                elif waiting_for_phone:
                    channel.remove_reply_keyboard(chat_id, reply_record.text)
                else:
                    active_id = action.get("product_id") or state.get("active_product_id")
                    buttons = []
                    if active_id:
                        product = db.query(ProductORM).filter_by(id=active_id).first()
                        if product and product.sizes:
                            buttons.extend(
                                {"text": f"Size {size}", "callback_data": f"size:{size}"}
                                for size in product.sizes
                            )
                            buttons.extend(
                                [
                                    {"text": "Confirm order", "callback_data": "confirm_order"},
                                    {"text": "Talk to a person", "callback_data": "escalate_human"},
                                ]
                            )
                    if buttons:
                        channel.send_buttons(chat_id, reply_record.text, buttons)
                    else:
                        channel.remove_reply_keyboard(chat_id, reply_record.text)
                reply_record.delivery_status = "sent"
                db.commit()
            except TelegramProviderError as exc:
                logger.warning("Could not deliver Telegram reply: %s", exc)
                reply_record.delivery_status = "failed"
                reply_record.delivery_error = type(exc).__name__
                db.commit()
                raise

    return {"ok": True, "status": result.get("status")}


@router.post("/webhooks/telegram/{tenant_id}")
async def receive_telegram_webhook(
    tenant_id: str,
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(
        default=None, alias="X-Telegram-Bot-Api-Secret-Token"
    ),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Verify, dedupe, and queue or process a Telegram update."""
    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=401, detail="Invalid Telegram secret token.")

    with activate_tenant(db, tenant_id):
        expected_secret = tenant_setting("TELEGRAM_SECRET_TOKEN")
        if (
            not expected_secret
            or not x_telegram_bot_api_secret_token
            or not secrets.compare_digest(x_telegram_bot_api_secret_token, expected_secret)
        ):
            raise HTTPException(status_code=401, detail="Invalid Telegram secret token.")

        try:
            payload = json.loads(await request.body())
            if not isinstance(payload, dict):
                raise ValueError("Payload must be a JSON object")
        except Exception as exc:
            raise HTTPException(
                status_code=400, detail="Invalid Telegram webhook payload."
            ) from exc

        update_id = payload.get("update_id")
        if update_id is not None:
            db.add(
                WebhookOutboxORM(
                    event_key=_telegram_update_event_key(tenant_id, update_id),
                    event_type="telegram_update",
                    payload=json.dumps({"update_id": update_id}),
                    status="processed",
                )
            )
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                return {"ok": True, "duplicate": True}

        if "edited_message" in payload:
            return {"ok": True, "ignored": "edited_message"}
        if not payload.get("message") and "callback_query" not in payload:
            return {"ok": True, "ignored": "unsupported_event"}
        if settings.TELEGRAM_ASYNC_PROCESSING:
            from core.queue import WebhookJob, webhook_queue

            try:
                await run_in_threadpool(
                    webhook_queue.enqueue,
                    WebhookJob(event_type="telegram_webhook", tenant_id=tenant_id, payload=payload),
                )
            except Exception as exc:
                release_telegram_update_dedupe(db, tenant_id, update_id, payload)
                if settings.APP_ENV in {"production", "staging"}:
                    raise HTTPException(
                        status_code=503,
                        detail="Telegram processing queue is unavailable. Telegram may retry this update.",
                    ) from exc
                raise
            return {"ok": True}

        try:
            return await run_in_threadpool(
                process_telegram_update, payload, tenant_id, db, request=request
            )
        except HTTPException as exc:
            if exc.status_code >= 500:
                release_telegram_update_dedupe(db, tenant_id, update_id, payload)
            raise
        except Exception:
            release_telegram_update_dedupe(db, tenant_id, update_id, payload)
            raise
