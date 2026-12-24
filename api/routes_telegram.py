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
import json
import logging
import secrets
import threading
import time
from contextlib import contextmanager
from secrets import token_hex
from typing import Any, Iterator

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agents.payouts.digest import LINK_COMMAND, link_chat
from api.routes_chat import process_incoming_message
from api.telegram_menu import (
    BOT_COMMANDS,
    MENU_PREFIXES,
    build_menu_screen,
    main_menu_buttons,
    main_menu_text,
    resolve_command,
)
from core.channels import TelegramProviderError, get_channel
from core.config import settings
from core.notifications import notify_new_escalation
from core.schemas import IncomingMessage
from core.security import require_owner_access, require_seller_access
from core.tenants import activate_tenant, decrypt_tenant_settings, encrypt_tenant_settings, tenant_setting
from core.time import utcnow
from db.agent_models import WebhookOutboxORM
from db.base import get_db
from db.conversation_models import ConversationORM, MessageORM
from db.inventory_models import ProductORM
from db.pii import customer_lookup_hash
from db.tenant_models import TenantORM

logger = logging.getLogger(__name__)

router = APIRouter(tags=["telegram"])


class TelegramConnectPayload(BaseModel):
    bot_token: str = Field(min_length=10, max_length=128, description="Bot token provided by @BotFather")


def _get_telegram_channel():
    return get_channel("telegram")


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
        tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
        if not tenant:
            raise HTTPException(status_code=404, detail="Tenant not found.")

        # 1. Validate token with getMe
        try:
            me_resp = httpx.get(f"https://api.telegram.org/bot{bot_token}/getMe", timeout=12)
            me_data = me_resp.json() if me_resp.status_code == 200 else {}
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Could not reach Telegram API to verify bot token.") from exc

        if not me_data.get("ok"):
            raise HTTPException(status_code=400, detail="Invalid Telegram bot token. Verification with getMe failed.")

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
            raise HTTPException(status_code=502, detail="Failed to connect to Telegram setWebhook.") from exc

        if not set_data.get("ok"):
            desc = set_data.get("description", "Unknown error")
            raise HTTPException(status_code=502, detail=f"Telegram setWebhook failed: {desc}")

        # 4. Store token encrypted; NEVER log raw tokens
        if not settings.TENANT_ENCRYPTION_KEY:
            raise HTTPException(status_code=503, detail="Tenant encryption key is not configured.")

        values = decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
        values["TELEGRAM_BOT_TOKEN"] = bot_token
        values["TELEGRAM_BOT_USERNAME"] = bot_username
        values["TELEGRAM_SECRET_TOKEN"] = secret_token
        tenant.encrypted_settings = encrypt_tenant_settings(values)
        db.commit()

        # Publish the ☰ command menu so customers can tap instead of typing.
        menu_registered = bool(_get_telegram_channel().set_my_commands(BOT_COMMANDS).get("ok"))

        logger.info("Telegram bot @%s connected for tenant %s (webhook: %s)", bot_username, tenant.id, webhook_url)

        return {
            "status": "connected",
            "command_menu_registered": menu_registered,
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
    tenant_id = str(seller["tenant_id"])

    with activate_tenant(db, tenant_id):
        tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
        if not tenant:
            raise HTTPException(status_code=404, detail="Tenant not found.")

        values = decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
        token_configured = bool(values.get("TELEGRAM_BOT_TOKEN"))
        username = values.get("TELEGRAM_BOT_USERNAME")
        base_url = settings.API_BASE_URL.rstrip("/")
        webhook_url = f"{base_url}/webhooks/telegram/{tenant_id}" if token_configured else None

        return {
            "connected": token_configured,
            "bot_username": username,
            "webhook_url": webhook_url,
            "supports_buttons": True,
        }


@router.post("/channels/telegram/commands/refresh")
def refresh_telegram_command_menu(
    seller: dict[str, Any] = Depends(require_owner_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Re-publish the bot's command menu for an already-connected bot.

    Connecting a bot registers the menu, so this exists for bots connected before the
    menu did - and for re-publishing after the command list changes.
    """
    tenant_id = str(seller["tenant_id"])

    with activate_tenant(db, tenant_id):
        tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
        if not tenant:
            raise HTTPException(status_code=404, detail="Tenant not found.")
        if not tenant_setting("TELEGRAM_BOT_TOKEN"):
            raise HTTPException(status_code=400, detail="No Telegram bot is connected for this store.")

        result = _get_telegram_channel().set_my_commands(BOT_COMMANDS)
        if not result.get("ok"):
            raise HTTPException(status_code=502, detail="Telegram rejected the command menu update.")

        return {"status": "updated", "commands": [c["command"] for c in BOT_COMMANDS]}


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

        values = decrypt_tenant_settings(tenant.encrypted_settings) if tenant.encrypted_settings else {}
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

        return {"disconnected": True}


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
    if cq_id:
        cq_key = f"telegram_cq:{tenant_id}:{cq_id}"
        outbox_entry = WebhookOutboxORM(
            event_key=cq_key,
            event_type="telegram_callback",
            payload=json.dumps({"cq_id": cq_id, "data": callback_query.get("data")}),
            status="processed",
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
    conv = db.query(ConversationORM).filter_by(
        tenant_id=tenant_id,
        customer_id_hash=customer_hash,
        channel="telegram",
    ).first()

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
        # The message rows below need conv.id. Screens that query the catalog used to
        # autoflush it into existence; one that does not (help, hand to a person) hit a
        # NOT NULL violation on the very first button a new customer pressed.
        db.flush()
    if conv.bot_paused and data != "escalate_human":
        reply_text = "Our automated assistant is temporarily paused. Our team will assist you shortly."
        channel.send_text(chat_id, reply_text)
        return {"ok": True, "bot_paused": True, "reply": reply_text}

    state = dict(conv.state) if conv.state else {}
    reply_text = ""
    buttons: list[dict[str, str]] = []

    if data.startswith("size:"):
        selected_size = data.removeprefix("size:").strip()
        active_id = state.get("active_product_id")
        product = db.query(ProductORM).filter_by(id=active_id).first() if active_id else None
        if not product:
            product = db.query(ProductORM).filter(ProductORM.is_active.is_(True)).first()
            if product:
                state["active_product_id"] = product.id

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
        if not product:
            product = db.query(ProductORM).filter(ProductORM.is_active.is_(True)).first()
            if product:
                state["active_product_id"] = product.id

        if not product or not product.is_active:
            reply_text = "No active product selected. Please choose a product from our collection first."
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
            state["checkout_step"] = "need_name"
            state["pending_question"] = "checkout_name"
            reply_text = f"Great! Let's get your order placed for {product.name}. What is your full name?"
            buttons = [
                {"text": "Talk to a person", "callback_data": "escalate_human"},
            ]
    elif data == "escalate_human":
        for stale_key in (
            "pending_question", "checkout_step", "checkout_name", "checkout_phone",
            "checkout_address", "checkout_pin", "checkout_retries", "checkout_retry_step",
        ):
            state.pop(stale_key, None)
        conv.escalated_at = utcnow()
        conv.escalation_reason = "Customer requested human supervisor via Telegram button"
        notify_new_escalation(
            conversation_id=conv.id,
            customer_id=chat_id,
            channel="telegram",
            reason=conv.escalation_reason,
        )
        reply_text = "I've flagged this conversation for our team. A person will reply to you here shortly."
        buttons = []
    elif data.startswith(MENU_PREFIXES):
        reply_text, buttons = build_menu_screen(
            data, db, state,
            store_name=tenant_setting("STORE_NAME") or "our store",
            customer_hash=customer_hash,
        )
    else:
        reply_text = f"Option '{data}' recorded. How else can I help?"
        buttons = []

    conv.state = state
    conv.updated_at = utcnow()
    conv.last_customer_message_at = utcnow()

    # Save customer button press message and bot reply with unique scoped message IDs
    cq_hash = hashlib.sha256(f"{tenant_id}|telegram|{chat_id}|cq-{cq_id}".encode()).hexdigest()[:24]
    customer_msg = MessageORM(
        conversation_id=conv.id,
        message_id=f"msg-tg-cq-{cq_hash}",
        sender="customer",
        text=f"[Selected: {data}]",
        timestamp=utcnow(),
        confidence=1.0,
    )
    agent_msg = MessageORM(
        conversation_id=conv.id,
        message_id=f"reply-tg-{token_hex(8)}",
        sender="agent",
        text=reply_text,
        timestamp=utcnow(),
        confidence=1.0,
        delivery_status="sent",
    )
    db.add_all([customer_msg, agent_msg])
    db.commit()

    # Deliver reply to customer via Telegram bot
    try:
        if buttons:
            channel.send_buttons(chat_id, reply_text, buttons)
        else:
            channel.send_text(chat_id, reply_text)
    except TelegramProviderError as exc:
        logger.warning("Failed to send Telegram callback response: %s", exc)

    return {"ok": True, "callback_handled": True, "reply": reply_text}


TYPING_REFRESH_SECONDS = 4.0
TYPING_MAX_SECONDS = 60.0


@contextmanager
def _typing_while_working(channel: Any, chat_id: str) -> Iterator[None]:
    """Keep "typing..." showing in the chat for as long as the turn takes.

    A slow turn - a throttled model, a retry - used to look like a bot that had
    stopped answering, and customers tapped the same button again. Telegram drops the
    indicator after about five seconds, so a worker thread refreshes it until the
    reply is ready. It never raises and never blocks the reply.
    """
    if not settings.TELEGRAM_TYPING_INDICATOR:
        yield
        return

    stop = threading.Event()

    def _keep_typing() -> None:
        deadline = time.monotonic() + TYPING_MAX_SECONDS
        while not stop.is_set() and time.monotonic() < deadline:
            channel.send_typing(chat_id)
            stop.wait(TYPING_REFRESH_SECONDS)

    worker = threading.Thread(target=_keep_typing, name="telegram-typing", daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=1.0)


def _serve_menu_command(
    data: str,
    text: str,
    chat_id: str,
    msg_id: str,
    tenant_id: str,
    db: Session,
    channel: Any,
) -> dict[str, Any]:
    """Answer a typed command (/catalog, /stock, "menu", ...) with a menu screen.

    Typed commands and tapped buttons must land on the same screens, so both go
    through build_menu_screen rather than through the language model.
    """
    customer_hash = customer_lookup_hash(chat_id, tenant_id)
    conv = db.query(ConversationORM).filter_by(
        tenant_id=tenant_id,
        customer_id_hash=customer_hash,
        channel="telegram",
    ).first()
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

    if conv.bot_paused:
        paused = "Our automated assistant is temporarily paused. Our team will assist you shortly."
        try:
            channel.send_text(chat_id, paused)
        except TelegramProviderError as exc:
            logger.warning("Could not send Telegram pause notice: %s", exc)
        return {"ok": True, "bot_paused": True}

    state = dict(conv.state) if conv.state else {}
    buttons: list[dict[str, str]] = []

    if data == "escalate_human":
        for stale_key in (
            "pending_question", "checkout_step", "checkout_name", "checkout_phone",
            "checkout_address", "checkout_pin", "checkout_retries", "checkout_retry_step",
        ):
            state.pop(stale_key, None)
        conv.escalated_at = utcnow()
        conv.escalation_reason = "Customer asked for a person from the Telegram menu"
        notify_new_escalation(
            conversation_id=conv.id,
            customer_id=chat_id,
            channel="telegram",
            reason=conv.escalation_reason,
        )
        reply_text = "I've flagged this conversation for our team. A person will reply to you here shortly."
    else:
        reply_text, buttons = build_menu_screen(
            data, db, state,
            store_name=tenant_setting("STORE_NAME") or "our store",
            customer_hash=customer_hash,
        )

    conv.state = state
    conv.updated_at = utcnow()
    conv.last_customer_message_at = utcnow()

    cmd_hash = hashlib.sha256(f"{tenant_id}|telegram|{chat_id}|{msg_id}".encode()).hexdigest()[:24]
    db.add_all([
        MessageORM(conversation_id=conv.id, message_id=f"msg-tg-{cmd_hash}", sender="customer",
                   text=text, timestamp=utcnow()),
        MessageORM(conversation_id=conv.id, message_id=f"reply-tg-{token_hex(8)}", sender="agent",
                   text=reply_text, timestamp=utcnow(), confidence=1.0, delivery_status="sent",
                   escalated=data == "escalate_human"),
    ])
    db.commit()

    try:
        if buttons:
            channel.send_buttons(chat_id, reply_text, buttons)
        else:
            channel.send_text(chat_id, reply_text)
    except TelegramProviderError as exc:
        logger.warning("Could not deliver Telegram menu screen: %s", exc)

    return {"ok": True, "menu_screen": data}


def process_telegram_update(
    payload: dict[str, Any],
    tenant_id: str,
    db: Session,
    request: Request,
) -> dict[str, Any]:
    """Dedupe and route one Telegram update, whether it arrived by webhook or by polling.

    The caller is responsible for authenticating the update (webhook secret token, or
    ownership of the polled bot token) and for having activated the tenant, so that
    tenant_setting() and the tenant-scoped queries below resolve correctly.
    """
    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    if not tenant:
        return {"ok": True, "ignored": "unknown_tenant"}

    # 4. Dedupe by update_id scoped by tenant
    update_id = payload.get("update_id")
    if update_id is not None:
        event_key = f"telegram:{tenant_id}:{update_id}"
        outbox_entry = WebhookOutboxORM(
            event_key=event_key,
            event_type="telegram_update",
            payload=json.dumps({"update_id": update_id}),
            status="processed",
        )
        db.add(outbox_entry)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return {"ok": True, "duplicate": True}

    # 5. Handle button presses (callback_query) directly without LLM
    if "callback_query" in payload:
        return handle_telegram_callback(payload["callback_query"], tenant_id, db)

    # 6. Check for message
    message_obj = payload.get("message")
    if not message_obj:
        return {"ok": True, "ignored": "unsupported_event"}

    # 7. Ignore groups, supergroups, and channels (only private chat supported)
    chat = message_obj.get("chat", {})
    chat_type = chat.get("type")
    if chat_type in ("group", "supergroup", "channel"):
        return {"ok": True, "ignored": "group_chat"}

    chat_id = str(chat.get("id"))
    text = str(message_obj.get("text", "")).strip()
    msg_id = str(message_obj.get("message_id"))

    if not text or not chat_id:
        return {"ok": True, "ignored": "empty_text"}

    channel = _get_telegram_channel()

    # The seller linking their own chat for payout digests. Handled before anything is
    # stored, so the one-time code never lands in a customer conversation.
    if text.split(maxsplit=1)[0].split("@", 1)[0].lower() == LINK_COMMAND:
        linked = link_chat(db, chat_id, text.partition(" ")[2].strip())
        db.commit()
        try:
            channel.send_text(chat_id, "Linked. Your daily payout update will come here around 9 am."
                              if linked else "That code is wrong or has expired. Get a new one from the Payouts page.")
        except TelegramProviderError as exc:
            logger.warning("Could not confirm the payout digest link: %s", exc)
        return {"ok": True, "seller_link": linked}

    # 8. Handle /start with deep-link payloads (t.me/<bot>?start=<product_id>)
    if text.startswith("/start"):
        payload_sku = text.removeprefix("/start").strip()
        customer_hash = customer_lookup_hash(chat_id, tenant_id)
        conv = db.query(ConversationORM).filter_by(
            customer_id_hash=customer_hash,
            channel="telegram",
        ).first()
        if not conv:
            conv = ConversationORM(
                customer_id=chat_id,
                channel="telegram",
                state={},
                created_at=utcnow(),
                updated_at=utcnow(),
            )
            db.add(conv)
            db.flush()

        state = dict(conv.state) if conv.state else {}

        # /start is the customer restarting the conversation. Any half-finished
        # checkout has to go with it: leaving the collected fields in place made the
        # bot answer every later message with the next checkout prompt, whatever the
        # customer actually typed.
        for stale_key in (
            "pending_question", "checkout_step", "checkout_name", "checkout_phone",
            "checkout_address", "checkout_pin", "checkout_retries", "checkout_retry_step",
        ):
            state.pop(stale_key, None)

        if payload_sku:
            product = db.query(ProductORM).filter(
                ProductORM.is_active.is_(True),
                or_(
                    ProductORM.id == payload_sku,
                    ProductORM.id.ilike(f"%{payload_sku}%"),
                ),
            ).first()

            if product:
                state["active_product_id"] = product.id
                state["pending_question"] = "offer_buy"
                conv.state = state
                conv.updated_at = utcnow()
                conv.last_customer_message_at = utcnow()

                reply_text = (
                    f"✨ Welcome to {tenant.name}!\n\n"
                    f"*{product.name}*\n"
                    f"Category: {product.category}\n"
                    f"Price: ₹{product.price:,.2f}\n\n"
                    f"{product.description}\n\n"
                    "Tap a size below or confirm to get started:"
                )
                buttons = []
                if product.sizes:
                    for s in product.sizes:
                        buttons.append({"text": f"Size {s}", "callback_data": f"size:{s}"})
                buttons.append({"text": "Confirm order", "callback_data": "confirm_order"})
                buttons.append({"text": "Talk to a person", "callback_data": "escalate_human"})

                start_hash = hashlib.sha256(f"{tenant_id}|telegram|{chat_id}|{msg_id}".encode()).hexdigest()[:24]
                customer_record = MessageORM(
                    conversation_id=conv.id,
                    message_id=f"msg-tg-{start_hash}",
                    sender="customer",
                    text=text,
                    timestamp=utcnow(),
                )
                agent_record = MessageORM(
                    conversation_id=conv.id,
                    message_id=f"reply-tg-{token_hex(8)}",
                    sender="agent",
                    text=reply_text,
                    timestamp=utcnow(),
                    delivery_status="sent",
                )
                db.add_all([customer_record, agent_record])
                db.commit()

                try:
                    channel.send_buttons(chat_id, reply_text, buttons)
                except TelegramProviderError as exc:
                    logger.warning("Could not send Telegram deep link buttons: %s", exc)

                return {"ok": True, "started_product": product.id}

        # Plain /start without deep link: open the main menu.
        reply_text = (
            f"Welcome to {tenant.name}! 👋\n\n"
            f"{main_menu_text(tenant.name)}"
        )
        buttons = main_menu_buttons()
        conv.state = state
        conv.last_customer_message_at = utcnow()
        conv.updated_at = utcnow()
        plain_start_hash = hashlib.sha256(f"{tenant_id}|telegram|{chat_id}|{msg_id}".encode()).hexdigest()[:24]
        db.add_all([
            MessageORM(conversation_id=conv.id, message_id=f"msg-tg-{plain_start_hash}", sender="customer", text=text, timestamp=utcnow()),
            MessageORM(conversation_id=conv.id, message_id=f"reply-tg-{token_hex(8)}", sender="agent", text=reply_text, timestamp=utcnow(), delivery_status="sent"),
        ])
        db.commit()

        try:
            channel.send_buttons(chat_id, reply_text, buttons)
        except TelegramProviderError as exc:
            logger.warning("Could not send Telegram start message: %s", exc)

        return {"ok": True, "started": True}

    # 9. Typed menu commands (/catalog, /stock, "menu", ...) skip the language model
    menu_target = resolve_command(text)
    if menu_target:
        return _serve_menu_command(menu_target, text, chat_id, msg_id, tenant_id, db, channel)

    # 10. Standard incoming text message: process through orchestrator
    inbound = IncomingMessage(
        message_id=f"tg-{msg_id}",
        customer_id=chat_id,
        channel="telegram",
        text=text,
        has_media=bool(message_obj.get("photo") or message_obj.get("document")),
        timestamp=utcnow(),
    )

    try:
        with _typing_while_working(channel, chat_id):
            result = process_incoming_message(inbound, request, db)
    except Exception:
        # A failure here means the turn was rolled back: no reply row, and the
        # conversation still holds whatever state it had. Saying nothing left the
        # customer waiting mid-checkout and looked like the bot had ignored them, so
        # tell them plainly and invite them to resend the same answer.
        db.rollback()
        logger.exception("Could not process Telegram message for tenant %s.", tenant_id)
        try:
            channel.send_text(
                chat_id,
                "Sorry - something went wrong on our side and I couldn't save that. "
                "Please send it once more, and I'll pick up where we left off.",
            )
        except TelegramProviderError as exc:
            logger.warning("Could not deliver Telegram failure notice: %s", exc)
        return {"ok": True, "status": "processing_failed"}

    if result.get("reply_message_id"):
        reply_record = db.query(MessageORM).filter_by(message_id=result["reply_message_id"]).first()
        if reply_record and reply_record.text:
            try:
                # Check if action or state includes size choices to provide buttons
                active_id = result.get("action", {}).get("product_id") if result.get("action") else None
                buttons = []
                if active_id:
                    product = db.query(ProductORM).filter_by(id=active_id).first()
                    if product and product.sizes:
                        for s in product.sizes:
                            buttons.append({"text": f"Size {s}", "callback_data": f"size:{s}"})
                        buttons.append({"text": "Confirm order", "callback_data": "confirm_order"})
                        buttons.append({"text": "Talk to a person", "callback_data": "escalate_human"})

                if buttons:
                    channel.send_buttons(chat_id, reply_record.text, buttons)
                else:
                    channel.send_text(chat_id, reply_record.text)
                reply_record.delivery_status = "sent"
                db.commit()
            except TelegramProviderError as exc:
                logger.warning("Could not deliver Telegram reply: %s", exc)
                reply_record.delivery_status = "failed"
                reply_record.delivery_error = type(exc).__name__
                db.commit()

    return {"ok": True, "status": result.get("status")}


@router.post("/webhooks/telegram/{tenant_id}")
async def receive_telegram_webhook(
    tenant_id: str,
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None, alias="X-Telegram-Bot-Api-Secret-Token"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Ingest, verify, dedupe, and route Telegram webhook events for a specific tenant."""
    # 1. Lookup tenant
    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found.")

    # 2. Verify webhook secret_token
    with activate_tenant(db, tenant_id):
        expected_secret = tenant_setting("TELEGRAM_SECRET_TOKEN")
        if not expected_secret or not x_telegram_bot_api_secret_token or not secrets.compare_digest(
            x_telegram_bot_api_secret_token, expected_secret
        ):
            raise HTTPException(status_code=401, detail="Invalid Telegram secret token.")

        # 3. Parse JSON payload
        try:
            body = await request.body()
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise ValueError("Payload must be a JSON object")
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid Telegram webhook payload.") from exc

        # 4-9. Dedupe and route the update (shared with the polling worker)
        return process_telegram_update(payload, tenant_id, db, request)
