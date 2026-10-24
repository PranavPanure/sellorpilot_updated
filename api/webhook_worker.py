"""Background worker for asynchronous Redis-backed webhook queue processing."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from starlette.requests import Request

from agents.inventory.factory import get_inventory_service_for_tenant
from agents.inventory.shopify_provider import ShopifyInventoryService
from agents.inventory.woocommerce_provider import WooCommerceInventoryService
from core.metrics import metrics_collector
from core.queue import WebhookJob, webhook_queue
from core.tenants import activate_tenant
from db.base import SessionLocal
from db.tenant_scope import current_tenant_id

logger = logging.getLogger("sellerpilot.webhook_worker")


def process_webhook_job(job: WebhookJob, app: Any = None) -> None:
    """Synchronously dispatch and execute a single webhook job inside DB transaction."""
    event_type = job.event_type
    tenant_id = job.tenant_id
    payload = job.payload

    with SessionLocal() as db:
        with activate_tenant(db, tenant_id):
            if event_type == "shopify_webhook":
                _process_shopify_webhook(job, db)
            elif event_type == "woocommerce_webhook":
                _process_woocommerce_webhook(job, db)
            elif event_type == "meta_webhook":
                _process_meta_webhook(job, db, app)
            elif event_type == "telegram_webhook":
                _process_telegram_webhook(job, db, app)
            elif event_type == "payment_webhook":
                _process_payment_webhook(job, db)
            else:
                logger.info("Skipping unhandled webhook job event_type=%s job_id=%s", event_type, job.job_id)


def _process_shopify_webhook(job: WebhookJob, db) -> None:
    tenant_id = job.tenant_id
    service = get_inventory_service_for_tenant(tenant_id, db=db)
    if not isinstance(service, ShopifyInventoryService):
        service = ShopifyInventoryService(tenant_id=tenant_id)

    topic = job.headers.get("x-shopify-topic") or job.headers.get("topic") or ""
    payload = job.payload
    if isinstance(payload, str):
        payload = json.loads(payload)

    if topic in ("products/create", "products/update"):
        service.sync_product_from_shopify(payload)
    elif topic == "products/delete":
        service.remove_product_from_shopify(payload)
    elif topic == "inventory_levels/update":
        service.sync_inventory_level_from_shopify(payload)
    else:
        logger.info("Shopify webhook topic %s processed without catalog action", topic)


def _process_woocommerce_webhook(job: WebhookJob, db) -> None:
    tenant_id = job.tenant_id
    service = get_inventory_service_for_tenant(tenant_id, db=db)
    if not isinstance(service, WooCommerceInventoryService):
        service = WooCommerceInventoryService(tenant_id=tenant_id)

    topic = job.headers.get("x-wc-webhook-topic") or job.headers.get("topic") or ""
    topic_normalized = topic.lower()
    payload = job.payload
    if isinstance(payload, str):
        payload = json.loads(payload)

    if "product.created" in topic_normalized or "product.updated" in topic_normalized:
        service.sync_product_from_woocommerce(payload)
    elif "product.deleted" in topic_normalized:
        service.remove_product_from_woocommerce(payload)
    elif "inventory" in topic_normalized or "stock" in topic_normalized:
        service.sync_inventory_level_from_woocommerce(payload)
    else:
        logger.info("WooCommerce webhook topic %s processed without catalog action", topic)


def _process_meta_webhook(job: WebhookJob, db, app: Any) -> None:
    from api.routes_meta import _apply_delivery_statuses
    from core.meta import meta_cloud
    from api.routes_chat import process_incoming_message
    from db.conversation_models import ConversationORM, MessageORM
    from datetime import timedelta
    from core.time import utcnow

    payload = job.payload
    if isinstance(payload, str):
        payload = json.loads(payload)

    _apply_delivery_statuses(payload, db)
    messages = meta_cloud.incoming_messages(payload)

    request = Request({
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
    })

    for message in messages:
        result = process_incoming_message(message, request, db)
        if result.get("opted_out") or not result.get("reply_message_id"):
            continue
        reply = db.query(MessageORM).filter_by(message_id=result["reply_message_id"]).first()
        conversation = db.query(ConversationORM).filter_by(id=result["conversation_id"]).first()
        if not reply or not conversation or conversation.opted_out:
            continue
        if conversation.channel == "whatsapp" and conversation.last_customer_message_at and \
                utcnow() - conversation.last_customer_message_at > timedelta(hours=24):
            meta_cloud.send_whatsapp_template(conversation.customer_id, reply.text)
        else:
            from core.channels import get_channel
            get_channel(conversation.channel).send_text(conversation.customer_id, reply.text)
        reply.delivery_status = "sent"
        db.commit()


def _process_telegram_webhook(job: WebhookJob, db, app: Any) -> None:
    from api.routes_telegram import handle_telegram_callback
    from api.routes_chat import process_incoming_message
    from core.channels import TelegramProviderError, get_channel
    from core.schemas import IncomingMessage
    from core.time import utcnow
    from db.conversation_models import MessageORM
    from db.inventory_models import ProductORM

    payload = job.payload
    if isinstance(payload, str):
        payload = json.loads(payload)

    tenant_id = job.tenant_id
    if "callback_query" in payload:
        handle_telegram_callback(payload["callback_query"], tenant_id, db)
        return

    message_obj = payload.get("message")
    if not message_obj:
        return

    chat = message_obj.get("chat", {})
    if chat.get("type") in ("group", "supergroup", "channel"):
        return

    chat_id = str(chat.get("id"))
    text = str(message_obj.get("text", "")).strip()
    msg_id = str(message_obj.get("message_id"))
    if not text or not chat_id:
        return

    request = Request({
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": f"/webhooks/telegram/{tenant_id}",
        "raw_path": f"/webhooks/telegram/{tenant_id}".encode(),
        "query_string": b"",
        "headers": [],
        "server": ("sellerpilot", 443),
        "client": ("telegram-worker", 0),
        "app": app,
    })

    inbound = IncomingMessage(
        message_id=f"tg-{msg_id}",
        customer_id=chat_id,
        channel="telegram",
        text=text,
        has_media=bool(message_obj.get("photo") or message_obj.get("document")),
        timestamp=utcnow(),
    )
    result = process_incoming_message(inbound, request, db)
    if result.get("reply_message_id"):
        reply_record = db.query(MessageORM).filter_by(message_id=result["reply_message_id"]).first()
        if reply_record and reply_record.text:
            channel = get_channel("telegram")
            try:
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


def _process_payment_webhook(job: WebhookJob, db) -> None:
    from api.routes_orders import (
        OrderORM, RazorpayEventORM, restore_unpaid_order_stock, send_customer_order_status_message
    )
    from db.agent_models import WebhookOutboxORM

    event = job.payload
    if isinstance(event, str):
        event = json.loads(event)

    event_id = job.headers.get("event_id") or job.headers.get("x-razorpay-event-id") or job.job_id
    event_type = event.get("event", "unknown")
    tenant_id = job.tenant_id

    if event_type.startswith("subscription.") or (
        event_type == "payment.failed" and (
            "subscription" in str(event.get("payload", {}).get("payment", {}).get("entity", {}).get("description", ""))
            or "subscription" in event.get("payload", {})
        )
    ):
        from api.routes_billing import process_subscription_webhook_payload
        process_subscription_webhook_payload(db, event, event_id)
        return

    if event_type not in ("payment.captured", "payment.failed", "payment_link.paid"):
        return

    payload = event["payload"]
    payment = (payload["payment_link"]["entity"] if event_type == "payment_link.paid"
               else payload["payment"]["entity"])

    if event_type == "payment_link.paid":
        order = db.query(OrderORM).filter(
            OrderORM.razorpay_payment_link_id == payment.get("id"),
            OrderORM.order_id == payment.get("reference_id"),
        ).with_for_update().first()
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
        return

    if event_type in ("payment.captured", "payment_link.paid"):
        if order.stock_restored:
            order.status = "payment_review"
            order.razorpay_payment_id = (event["payload"].get("payment", {}).get("entity", {}).get("id")
                if event_type == "payment_link.paid" else payment.get("id"))
            db.add(WebhookOutboxORM(
                event_key=f"late-payment:{event_id}",
                event_type="seller_escalation",
                payload=json.dumps({
                    "conversation_id": None,
                    "message_id": event_id,
                    "reason": f"Payment arrived after stock reservation expired for order {order.order_id}. Review refund or restock.",
                }),
            ))
        elif order.status in ("awaiting_payment", "pending_payment"):
            order.status = "paid"
            order.razorpay_payment_id = (event["payload"].get("payment", {}).get("entity", {}).get("id")
                if event_type == "payment_link.paid" else payment.get("id"))
            send_customer_order_status_message(db, order, "paid")
            try:
                inv_service = get_inventory_service_for_tenant(tenant_id, db=db)
                if hasattr(inv_service, "create_order"):
                    store_order = inv_service.create_order({
                        "line_items": [{
                            "variant_id": order.variant_id or order.product_id,
                            "quantity": order.quantity,
                            "price": str(order.unit_price),
                        }],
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
                    })
                    if store_order and store_order.get("external_order_id"):
                        order.external_order_id = str(store_order["external_order_id"])
            except Exception as exc:
                logger.warning("Could not sync order back to external store: %s", exc)
    elif event_type == "payment.failed" and order.status != "paid":
        restore_unpaid_order_stock(db, order, "payment_failed")
    db.commit()


def run_webhook_batch(app: Any = None, limit: int = 10) -> int:
    """Drain and execute a batch of ready jobs from the webhook queue."""
    processed = 0
    for _ in range(limit):
        job = webhook_queue.dequeue()
        if not job:
            break
        try:
            process_webhook_job(job, app=app)
            metrics_collector.record_webhook_processed(job.event_type)
            processed += 1
            logger.info("Successfully processed webhook job %s (type=%s)", job.job_id, job.event_type)
        except Exception as exc:
            logger.exception("Error processing webhook job %s (type=%s): %s", job.job_id, job.event_type, exc)
            webhook_queue.retry(job, error=str(exc))
    return processed


async def webhook_worker_loop(app: Any = None) -> None:
    """Continuous background worker loop for async webhook ingestion."""
    logger.info("Starting background webhook worker loop.")
    while True:
        try:
            processed = await asyncio.to_thread(run_webhook_batch, app=app, limit=20)
            if processed == 0:
                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            logger.info("Webhook worker loop cancelled.")
            break
        except Exception:
            logger.exception("Unexpected error in webhook worker loop iteration.")
            await asyncio.sleep(1.0)
