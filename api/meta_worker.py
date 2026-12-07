"""Persistent worker loop for signed Meta messages and seller escalations."""

import asyncio
import hashlib
import json
import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import or_, update
from sqlalchemy.orm import Session
from starlette.requests import Request

from api.routes_chat import process_incoming_message
from core.meta import meta_cloud
from core.notifications import send_seller_notification
from core.schemas import IncomingMessage
from core.schemas import Event
from core.time import utcnow
from core.tenants import activate_tenant
from db.tenant_scope import current_tenant_id
from db.agent_models import WebhookOutboxORM
from db.base import SessionLocal
from db.conversation_models import ConversationORM, MessageORM
from db.inventory_models import InventoryAlertORM

logger = logging.getLogger(__name__)


def _claim_one(db: Session) -> WebhookOutboxORM | None:
    now = utcnow()
    candidate = (
        db.query(WebhookOutboxORM)
        .filter(
            WebhookOutboxORM.available_at <= now,
            or_(
                WebhookOutboxORM.status == "pending",
                (WebhookOutboxORM.status == "processing")
                & (WebhookOutboxORM.claimed_at <= now - timedelta(minutes=5)),
            ),
        )
        .order_by(WebhookOutboxORM.created_at)
        .first()
    )
    if not candidate:
        return None
    claimed = db.execute(
        update(WebhookOutboxORM)
        .where(
            WebhookOutboxORM.id == candidate.id,
            or_(
                WebhookOutboxORM.status == "pending",
                (WebhookOutboxORM.status == "processing")
                & (WebhookOutboxORM.claimed_at <= now - timedelta(minutes=5)),
            ),
        )
        .values(status="processing", claimed_at=now, attempts=WebhookOutboxORM.attempts + 1)
    )
    if claimed.rowcount != 1:
        db.rollback()
        return None
    db.commit()
    return db.query(WebhookOutboxORM).filter_by(id=candidate.id).first()


def _process_meta_message(app: Any, event: WebhookOutboxORM, db: Session) -> None:
    envelope = json.loads(event.payload)
    message = IncomingMessage.model_validate(envelope)
    request = Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": "/webhooks/meta",
            "raw_path": b"/webhooks/meta",
            "query_string": b"",
            "headers": [],
            "server": ("sellerpilot", 443),
            "client": ("meta-worker", 0),
            "app": app,
        }
    )
    result = process_incoming_message(message, request, db)
    if result.get("opted_out") or not result.get("reply_message_id"):
        event.status = "processed"
        event.last_error = None
        db.commit()
        return
    reply = db.query(MessageORM).filter_by(message_id=result["reply_message_id"]).first()
    conversation = db.query(ConversationORM).filter_by(id=result["conversation_id"]).first()
    if not reply or not conversation or conversation.opted_out:
        event.status = "processed"
        db.commit()
        return
    if reply.delivery_status == "sent" or (
        result.get("status") == "already_processed" and result.get("delivery_status") == "sent"
    ):
        event.status = "processed"
        event.last_error = None
        db.commit()
        return
    if (
        conversation.channel == "whatsapp"
        and conversation.last_customer_message_at
        and utcnow() - conversation.last_customer_message_at > timedelta(hours=24)
    ):
        response = meta_cloud.send_whatsapp_template(conversation.customer_id, reply.text)
    else:
        from core.channels import get_channel

        response = get_channel(conversation.channel).send_text(conversation.customer_id, reply.text)
    provider_messages = response.get("messages") or []
    reply.provider_message_id = provider_messages[0].get("id") if provider_messages else None
    reply.delivery_status = "sent"
    reply.delivery_error = None
    event.status = "processed"
    event.last_error = None
    db.commit()


def run_outbox_batch(app: Any, limit: int = 20) -> int:
    processed = 0
    global_token = current_tenant_id.set("*")
    try:
        for _ in range(limit):
            with SessionLocal() as db:
                event = _claim_one(db)
                if not event:
                    break
                event_id, event_type, event_payload, tenant_id = (
                    event.id,
                    event.event_type,
                    event.payload,
                    event.tenant_id,
                )
                with activate_tenant(db, tenant_id):
                    try:
                        if event_type in ("meta_message", "telegram_message"):
                            _process_meta_message(app, event, db)
                        elif event_type == "inventory_alert":
                            data = json.loads(event_payload)
                            action = app.state.orchestrator.process_event(
                                Event(type="low_stock", payload={"product_id": data["product_id"]})
                            )
                            alert = (
                                db.query(InventoryAlertORM).filter_by(id=data["alert_id"]).first()
                            )
                            if alert:
                                alert.dispatched_at = utcnow()
                            if action.escalate:
                                db.add(
                                    WebhookOutboxORM(
                                        event_key=f"inventory-escalation:{data['alert_id']}",
                                        event_type="seller_escalation",
                                        payload=json.dumps(
                                            {
                                                "conversation_id": None,
                                                "message_id": f"inventory-{data['alert_id']}",
                                                "reason": action.escalation_reason
                                                or action.response_text,
                                            }
                                        ),
                                    )
                                )
                            event.status = "processed"
                            event.last_error = None
                            db.commit()
                        elif event_type == "seller_escalation":
                            data = json.loads(event_payload)
                            subject = "SellerPilot needs your attention"
                            message = f"Conversation {data['conversation_id']} needs review. Reason: {data['reason']}"
                            if send_seller_notification(
                                subject=subject,
                                message=message,
                                conversation_id=data["conversation_id"],
                            ):
                                event.status = "processed"
                            else:
                                event.status = "skipped"
                            event.last_error = None
                            db.commit()
                        else:
                            event.status = "skipped"
                            db.commit()
                        processed += 1
                    except Exception as exc:
                        db.rollback()
                        retry = db.query(WebhookOutboxORM).filter_by(id=event_id).first()
                        if retry:
                            retry.status = "pending"
                            retry.last_error = type(exc).__name__
                            retry.available_at = utcnow() + timedelta(
                                seconds=min(300, 2 ** min(retry.attempts, 8))
                            )
                            retry.claimed_at = None
                            if event_type in ("meta_message", "telegram_message"):
                                try:
                                    message = IncomingMessage.model_validate_json(event_payload)
                                    scoped = hashlib.sha256(
                                        f"{tenant_id}|{message.channel}|{message.customer_id}|{message.message_id}".encode()
                                    ).hexdigest()
                                    reply = (
                                        db.query(MessageORM)
                                        .filter_by(message_id=f"reply-msg-{scoped}")
                                        .first()
                                    )
                                    if reply:
                                        reply.delivery_status = "failed"
                                        reply.delivery_error = type(exc).__name__
                                except Exception:
                                    pass
                            db.commit()
                        logger.warning(
                            "Background event retry scheduled type=%s error=%s",
                            event_type,
                            type(exc).__name__,
                        )
        return processed
    finally:
        current_tenant_id.reset(global_token)


async def outbox_worker(app: Any) -> None:
    while True:
        try:
            await asyncio.to_thread(run_outbox_batch, app)
        except Exception:
            logger.exception("Background outbox worker iteration failed.")
        await asyncio.sleep(2)
