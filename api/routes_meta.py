"""Signature-verified Meta webhook intake and delivery status callbacks."""
import hashlib
import json
import secrets

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.config import settings
from core.meta import meta_cloud
from core.security import require_seller_access
from db.agent_models import WebhookOutboxORM
from db.base import get_db
from db.conversation_models import MessageORM
from db.tenant_models import TenantORM
from db.tenant_scope import current_tenant_id
from core.tenants import tenant_setting
from core.queue import WebhookJob, webhook_queue

router = APIRouter(prefix="/webhooks/meta", tags=["Meta webhooks"])


@router.get("")
def verify_meta_webhook(
    mode: str | None = Query(default=None, alias="hub.mode"),
    token: str | None = Query(default=None, alias="hub.verify_token"),
    challenge: str | None = Query(default=None, alias="hub.challenge"),
) -> str:
    if not settings.META_WEBHOOK_VERIFY_TOKEN:
        raise HTTPException(status_code=503, detail="Meta webhook verification is not configured.")
    if mode == "subscribe" and token and secrets.compare_digest(token, settings.META_WEBHOOK_VERIFY_TOKEN) and challenge:
        return challenge
    raise HTTPException(status_code=403, detail="Meta webhook verification failed.")


def _apply_delivery_statuses(payload: dict, db: Session) -> int:
    updated = 0
    allowed = {"sent", "delivered", "read", "failed"}
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for status in value.get("statuses", []):
                provider_id = status.get("id")
                delivery_status = status.get("status")
                if not provider_id or delivery_status not in allowed:
                    continue
                message = db.query(MessageORM).filter_by(provider_message_id=provider_id).first()
                if message:
                    message.delivery_status = delivery_status
                    errors = status.get("errors") or []
                    message.delivery_error = "MetaDeliveryError" if delivery_status == "failed" and errors else None
                    updated += 1
    if updated:
        db.commit()
    return updated


@router.post("")
async def receive_meta_webhook(
    request: Request,
    signature: str | None = Header(default=None, alias="X-Hub-Signature-256"),
    db: Session = Depends(get_db),
) -> dict:
    """Verify, persist, and acknowledge; slow orchestration runs in the outbox worker."""
    body = await request.body()
    if len(body) > 1024 * 1024:
        raise HTTPException(status_code=413, detail="Meta webhook payload exceeds 1 MB.")
    if not meta_cloud.verify_signature(body, signature):
        raise HTTPException(status_code=401, detail="Invalid Meta webhook signature.")
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid Meta webhook payload.") from exc

    provider_ids: set[str] = set()
    for entry in payload.get("entry", []):
        if entry.get("id"):
            provider_ids.add(str(entry["id"]))
        for change in entry.get("changes", []):
            phone_id = (change.get("value", {}).get("metadata", {}) or {}).get("phone_number_id")
            if phone_id:
                provider_ids.add(str(phone_id))
    if provider_ids:
        tenant_query = db.query(TenantORM)
        matches = tenant_query.filter(
            (TenantORM.meta_page_id.in_(provider_ids)) | (TenantORM.meta_phone_number_id.in_(provider_ids))
        ).all()
        if len(matches) > 1:
            raise HTTPException(status_code=409, detail="Meta webhook tenant mapping is ambiguous.")
        tenant_id = matches[0].id if matches else None
    else:
        tenant_id = settings.TENANT_ID if settings.APP_ENV != "production" else None
    if tenant_id is None:
        raise HTTPException(status_code=404, detail="Meta webhook is not mapped to a tenant.")
    tenant_token = current_tenant_id.set(tenant_id)
    try:
        statuses_updated = _apply_delivery_statuses(payload, db)
        messages = meta_cloud.incoming_messages(payload)
        queued = 0
        for message in messages:
            identity = f"{tenant_id}|{message.channel}|{message.customer_id}|{message.message_id}".encode()
            event_key = "meta:" + hashlib.sha256(identity).hexdigest()
            db.add(WebhookOutboxORM(event_key=event_key, event_type="meta_message",
                                   payload=message.model_dump_json()))
            try:
                db.commit()
                queued += 1
            except IntegrityError:
                db.rollback()
                # The provider may redeliver an already persisted message; its unique
                # outbox key makes the enqueue operation idempotent.
        # Enqueue to Redis-backed webhook queue
        meta_job = WebhookJob(
            event_type="meta_webhook",
            tenant_id=tenant_id,
            payload=payload,
            headers={"x-hub-signature-256": signature or ""},
        )
        webhook_queue.enqueue(meta_job)

        return {"received": len(messages), "queued": queued, "statuses_updated": statuses_updated}
    finally:
        current_tenant_id.reset(tenant_token)


@router.get("/status", dependencies=[Depends(require_seller_access)])
def meta_integration_status() -> dict[str, bool | str]:
    return {
        "webhook": meta_cloud.webhook_configured,
        "access_token": bool(tenant_setting("META_ACCESS_TOKEN")),
        "whatsapp": bool(tenant_setting("META_ACCESS_TOKEN") and tenant_setting("META_WHATSAPP_PHONE_NUMBER_ID")),
        "instagram": bool(tenant_setting("META_ACCESS_TOKEN") and tenant_setting("META_INSTAGRAM_PAGE_ID")),
        "graph_api_version": settings.META_GRAPH_API_VERSION,
    }


@router.post("/sync-media", dependencies=[Depends(require_seller_access)])
def sync_instagram_catalog() -> dict[str, int]:
    """Seller-triggered Instagram hashtag-to-product sync; scheduled sync also runs."""
    from api.agent_scheduler import sync_instagram_media
    try:
        media = meta_cloud.recent_instagram_media()
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Instagram media sync is unavailable.") from exc
    return {"media_checked": len(media), "products_matched": sync_instagram_media(media)}
