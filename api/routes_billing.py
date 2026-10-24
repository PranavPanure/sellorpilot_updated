"""FastAPI routes for subscription plans, Razorpay Subscriptions billing, and webhooks.

Architectural Viva Notes:
1. Multi-Tiered Subscription Lifecycle:
   - Free Trial: Auto-provisioned 14-day trial for new tenants.
   - Paid Tiers: Starter (₹999/mo), Growth (₹2,999/mo), Scale (₹7,999/mo).
   - Razorpay Subscriptions API manages recurring card/UPI mandates.
2. Webhook Idempotency & State Machine Transitions:
   - subscription.authenticated -> authenticated
   - subscription.activated -> active
   - subscription.charged -> active (cycle rollover & usage reset)
   - subscription.halted -> halted (retries exhausted; bot paused)
   - subscription.cancelled -> cancelled (effective immediately or end of cycle)
   - payment.failed -> past_due (grace window; seller alerted; bot paused)
3. Graceful Capacity Capping:
   - Never silently drop customer messages or crash.
   - Stop bot, queue human escalation, dispatch seller alert, inform customer.
"""

from datetime import datetime, timedelta
import json
import logging
from secrets import token_hex
from typing import Any, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.config import settings
from core.llm_budget import (
    get_or_create_subscription,
    get_tenant_billing_summary,
)
from core.notifications import (
    notify_payment_failure,
    notify_subscription_cancelled,
)
from core.payments import PaymentProviderError, razorpay_gateway
from core.plans import get_all_plans, get_plan
from core.security import require_owner_access, require_seller_access
from core.tenants import tenant_setting
from core.time import utcnow
from db.base import get_db
from db.billing_models import TenantMonthlyUsageORM, TenantSubscriptionORM
from db.agent_models import WebhookOutboxORM
from db.security_models import RazorpayEventORM
from db.tenant_scope import current_tenant_id

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/billing", tags=["billing"])
webhook_router = APIRouter(prefix="/webhooks/razorpay", tags=["billing-webhooks"])


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------

class SubscribeRequest(BaseModel):
    plan_id: str = Field(..., description="Target plan ID ('starter', 'growth', 'scale')")


class SubscriptionVerifyRequest(BaseModel):
    razorpay_subscription_id: str = Field(..., description="Razorpay subscription ID")
    razorpay_payment_id: str = Field(..., description="Razorpay payment ID from checkout")
    razorpay_signature: str = Field(..., description="HMAC-SHA256 signature from checkout")


class CancelRequest(BaseModel):
    cancel_immediately: bool = Field(
        default=False,
        description="If True, cancel immediately. If False, cancel at end of current billing cycle."
    )


# ---------------------------------------------------------------------------
# Plans & Subscription Management Endpoints
# ---------------------------------------------------------------------------

@router.get("/plans")
def list_plans() -> dict[str, Any]:
    """Retrieve all available subscription plans, pricing, and resource allowances."""
    return {"plans": get_all_plans()}


@router.get("/subscription")
def get_subscription(
    seller: dict[str, Any] = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Retrieve the current tenant's subscription status, resource meters, and upgrade prompts."""
    tenant_id = str(seller["tenant_id"])
    return get_tenant_billing_summary(db, tenant_id)


@router.post("/subscribe")
def create_subscription(
    payload: SubscribeRequest,
    owner: dict[str, Any] = Depends(require_owner_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Initialize or upgrade to a recurring paid subscription via Razorpay."""
    target_plan_id = payload.plan_id.strip().lower()
    if target_plan_id not in ("starter", "growth", "scale"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid paid plan '{target_plan_id}'. Choose from: starter, growth, scale.",
        )

    plan = get_plan(target_plan_id)
    tenant_id = str(owner["tenant_id"])
    sub = get_or_create_subscription(db, tenant_id)

    # If already active on the same plan, reject redundant subscription
    if sub.status == "active" and sub.plan_id == target_plan_id and not sub.cancel_at_period_end:
        return {
            "status": "already_active",
            "subscription_id": sub.razorpay_subscription_id,
            "plan": plan.to_dict(),
            "message": f"Store is already active on the {plan.name} plan.",
        }

    # Create recurring subscription with Razorpay
    if razorpay_gateway.configured:
        try:
            rp_sub = razorpay_gateway.create_subscription(
                plan_id=plan.plan_id,
                total_count=12,
                notes={"tenant_id": tenant_id, "plan_id": plan.plan_id},
            )
            sub_id = rp_sub.get("id", f"sub_{token_hex(8)}")
        except PaymentProviderError as exc:
            logger.exception("Failed to create Razorpay subscription for tenant %s", tenant_id)
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    else:
        # Mock / local dev mode when Razorpay is not configured
        sub_id = f"sub_mock_{token_hex(8)}"

    sub.razorpay_subscription_id = sub_id
    sub.plan_id = plan.plan_id
    sub.cancel_at_period_end = False
    sub.updated_at = utcnow()
    db.commit()

    razorpay_key = tenant_setting("RAZORPAY_KEY_ID") or settings.RAZORPAY_KEY_ID

    return {
        "status": "created",
        "subscription_id": sub_id,
        "plan": plan.to_dict(),
        "razorpay_key_id": razorpay_key,
    }


@router.post("/verify")
def verify_subscription_payment(
    payload: SubscriptionVerifyRequest,
    owner: dict[str, Any] = Depends(require_owner_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Verify frontend Razorpay Subscriptions checkout callback signature and activate plan."""
    tenant_id = str(owner["tenant_id"])
    sub = get_or_create_subscription(db, tenant_id)

    if sub.razorpay_subscription_id != payload.razorpay_subscription_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Subscription ID does not match active record.",
        )

    # Signature verification: Razorpay checkout sends payment_id|subscription_id HMAC-SHA256
    is_valid = razorpay_gateway.verify_subscription_signature(
        subscription_id=payload.razorpay_subscription_id,
        payment_id=payload.razorpay_payment_id,
        signature=payload.razorpay_signature,
    )
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid subscription payment signature.",
        )

    # Activate subscription
    sub.status = "active"
    sub.current_period_start = utcnow()
    sub.current_period_end = utcnow() + timedelta(days=30)
    sub.cancel_at_period_end = False
    sub.updated_at = utcnow()
    db.commit()

    return {
        "status": "active",
        "subscription_id": sub.razorpay_subscription_id,
        "plan_id": sub.plan_id,
        "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
    }


@router.post("/cancel")
def cancel_subscription(
    payload: CancelRequest,
    owner: dict[str, Any] = Depends(require_owner_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Cancel subscription immediately or at the end of the current billing period."""
    tenant_id = str(owner["tenant_id"])
    sub = get_or_create_subscription(db, tenant_id)

    if sub.status not in ("active", "past_due", "paused"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Subscription with status '{sub.status}' cannot be cancelled.",
        )

    if sub.razorpay_subscription_id and razorpay_gateway.configured:
        try:
            razorpay_gateway.cancel_subscription(
                sub.razorpay_subscription_id,
                cancel_at_cycle_end=not payload.cancel_immediately,
            )
        except PaymentProviderError as exc:
            logger.warning("Remote Razorpay cancel subscription call returned: %s", exc)

    if payload.cancel_immediately:
        sub.status = "cancelled"
        sub.cancelled_at = utcnow()
        sub.cancel_at_period_end = False
    else:
        sub.cancel_at_period_end = True

    sub.updated_at = utcnow()
    db.commit()

    effective = "end of current billing cycle" if sub.cancel_at_period_end else "immediately"
    try:
        notify_subscription_cancelled(tenant_id=tenant_id, effective_date=effective)
    except Exception:
        logger.warning("Could not dispatch cancellation email to seller.")

    return {
        "status": sub.status,
        "cancel_at_period_end": sub.cancel_at_period_end,
        "effective": effective,
    }


@router.post("/resume")
def resume_subscription(
    owner: dict[str, Any] = Depends(require_owner_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Resume a paused subscription or cancel pending cancellation."""
    tenant_id = str(owner["tenant_id"])
    sub = get_or_create_subscription(db, tenant_id)

    if sub.status == "cancelled":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A cancelled subscription cannot be resumed. Subscribe to a new plan instead.",
        )

    if sub.razorpay_subscription_id and razorpay_gateway.configured and sub.status == "paused":
        try:
            razorpay_gateway.resume_subscription(sub.razorpay_subscription_id)
        except PaymentProviderError as exc:
            logger.warning("Remote Razorpay resume subscription call returned: %s", exc)

    sub.status = "active"
    sub.cancel_at_period_end = False
    sub.updated_at = utcnow()
    db.commit()

    return {"status": "active", "cancel_at_period_end": False}


# ---------------------------------------------------------------------------
# Subscription Webhook Processor (Shared by Dedicated & Unified Endpoints)
# ---------------------------------------------------------------------------

def process_subscription_webhook_payload(
    db: Session, event: dict[str, Any], event_id: str
) -> dict[str, Any]:
    """State machine processor for all Razorpay subscription lifecycle events."""
    event_type = event.get("event", "unknown")
    payload = event.get("payload", {})

    # Extract subscription entity if present
    sub_entity = payload.get("subscription", {}).get("entity", {})
    payment_entity = payload.get("payment", {}).get("entity", {})
    invoice_entity = payload.get("invoice", {}).get("entity", {})

    rp_sub_id = (
        sub_entity.get("id")
        or invoice_entity.get("subscription_id")
        or payment_entity.get("description")
    )
    notes = sub_entity.get("notes") or invoice_entity.get("notes") or payment_entity.get("notes") or {}
    tenant_id_from_notes = notes.get("tenant_id") if isinstance(notes, dict) else None

    # Resolve subscription record
    sub: Optional[TenantSubscriptionORM] = None
    if rp_sub_id:
        sub = db.query(TenantSubscriptionORM).filter_by(razorpay_subscription_id=rp_sub_id).first()
    if not sub and tenant_id_from_notes:
        sub = db.query(TenantSubscriptionORM).filter_by(tenant_id=tenant_id_from_notes).first()
    if not sub and current_tenant_id.get() and current_tenant_id.get() != "*":
        sub = db.query(TenantSubscriptionORM).filter_by(tenant_id=current_tenant_id.get()).first()

    if not sub:
        db.commit()
        logger.warning(
            "Subscription webhook received for unknown subscription '%s' (tenant: %s, event: %s)",
            rp_sub_id,
            tenant_id_from_notes,
            event_type,
        )
        return {"status": "unmatched_subscription", "event_id": event_id}

    target_tenant_id = sub.tenant_id

    # 1. subscription.authenticated
    if event_type == "subscription.authenticated":
        sub.status = "authenticated"
        sub.updated_at = utcnow()
        db.commit()
        return {"status": "authenticated", "subscription_id": sub.razorpay_subscription_id}

    # 2. subscription.activated
    if event_type == "subscription.activated":
        sub.status = "active"
        if sub_entity.get("current_start"):
            sub.current_period_start = datetime.fromtimestamp(sub_entity["current_start"])
        else:
            sub.current_period_start = utcnow()
        if sub_entity.get("current_end"):
            sub.current_period_end = datetime.fromtimestamp(sub_entity["current_end"])
        else:
            sub.current_period_end = utcnow() + timedelta(days=30)
        sub.updated_at = utcnow()
        db.commit()
        return {"status": "activated", "subscription_id": sub.razorpay_subscription_id}

    # 3. subscription.charged (recurring payment successful)
    if event_type == "subscription.charged":
        sub.status = "active"
        if sub_entity.get("current_start"):
            sub.current_period_start = datetime.fromtimestamp(sub_entity["current_start"])
        if sub_entity.get("current_end"):
            sub.current_period_end = datetime.fromtimestamp(sub_entity["current_end"])
        sub.updated_at = utcnow()

        # Advance billing cycle: ensure a fresh usage counter exists for this new cycle
        new_cycle = sub.current_period_start.strftime("%Y-%m") if sub.current_period_start else utcnow().strftime("%Y-%m")
        existing_usage = db.query(TenantMonthlyUsageORM).filter_by(
            tenant_id=target_tenant_id, billing_cycle=new_cycle
        ).first()
        if not existing_usage:
            db.add(TenantMonthlyUsageORM(
                tenant_id=target_tenant_id,
                billing_cycle=new_cycle,
                conversation_count=0,
                llm_call_count=0,
                updated_at=utcnow(),
            ))
        db.commit()
        return {"status": "charged", "subscription_id": sub.razorpay_subscription_id}

    # 4. payment.failed (recurring charge failed)
    if event_type == "payment.failed":
        sub.status = "past_due"
        sub.updated_at = utcnow()
        error_desc = payment_entity.get("error_description") or "Card declined or mandate failed"
        invoice_id = payment_entity.get("invoice_id") or invoice_entity.get("id")

        # Persist outbox event for retry
        event_key = f"billing_payment_failed:{target_tenant_id}:{event_id}"
        if not db.query(WebhookOutboxORM).filter_by(event_key=event_key).first():
            db.add(
                WebhookOutboxORM(
                    event_key=event_key,
                    event_type="payment_failure_alert",
                    payload=json.dumps({
                        "tenant_id": target_tenant_id,
                        "reason": error_desc,
                        "invoice_id": invoice_id,
                    }),
                    status="pending",
                    created_at=utcnow(),
                )
            )

        db.commit()

        # Send immediate seller alert
        try:
            notify_payment_failure(
                tenant_id=target_tenant_id,
                reason=error_desc,
                invoice_id=invoice_id,
            )
        except Exception:
            logger.warning("Could not dispatch payment failure alert email to seller.")

        return {"status": "past_due", "subscription_id": sub.razorpay_subscription_id}

    # 5. subscription.halted (all retries failed, service paused)
    if event_type == "subscription.halted":
        sub.status = "halted"
        sub.updated_at = utcnow()

        event_key = f"billing_sub_halted:{target_tenant_id}:{event_id}"
        if not db.query(WebhookOutboxORM).filter_by(event_key=event_key).first():
            db.add(
                WebhookOutboxORM(
                    event_key=event_key,
                    event_type="subscription_halted_alert",
                    payload=json.dumps({
                        "tenant_id": target_tenant_id,
                        "subscription_id": sub.razorpay_subscription_id,
                    }),
                    status="pending",
                    created_at=utcnow(),
                )
            )

        db.commit()

        try:
            notify_payment_failure(
                tenant_id=target_tenant_id,
                reason="Subscription halted after repeated payment failures.",
            )
        except Exception:
            logger.warning("Could not dispatch subscription halted alert to seller.")

        return {"status": "halted", "subscription_id": sub.razorpay_subscription_id}

    # 6. subscription.cancelled
    if event_type == "subscription.cancelled":
        sub.status = "cancelled"
        sub.cancelled_at = utcnow()
        sub.updated_at = utcnow()

        event_key = f"billing_sub_cancelled:{target_tenant_id}:{event_id}"
        if not db.query(WebhookOutboxORM).filter_by(event_key=event_key).first():
            db.add(
                WebhookOutboxORM(
                    event_key=event_key,
                    event_type="subscription_cancelled_alert",
                    payload=json.dumps({
                        "tenant_id": target_tenant_id,
                        "subscription_id": sub.razorpay_subscription_id,
                    }),
                    status="pending",
                    created_at=utcnow(),
                )
            )

        db.commit()

        try:
            notify_subscription_cancelled(tenant_id=target_tenant_id, effective_date="now")
        except Exception:
            logger.warning("Could not dispatch subscription cancellation alert to seller.")

        return {"status": "cancelled", "subscription_id": sub.razorpay_subscription_id}

    # 7. subscription.paused
    if event_type == "subscription.paused":
        sub.status = "paused"
        sub.updated_at = utcnow()
        db.commit()
        return {"status": "paused", "subscription_id": sub.razorpay_subscription_id}

    # 8. subscription.resumed
    if event_type == "subscription.resumed":
        sub.status = "active"
        sub.updated_at = utcnow()
        db.commit()
        return {"status": "resumed", "subscription_id": sub.razorpay_subscription_id}

    # Unhandled event types
    db.commit()
    return {"status": "unhandled_event", "event_type": event_type, "event_id": event_id}


# ---------------------------------------------------------------------------
# Dedicated Subscription Webhook Endpoint
# ---------------------------------------------------------------------------

@webhook_router.post("/subscriptions", include_in_schema=False)
async def razorpay_subscription_webhook(
    request: Request,
    signature: str | None = Header(default=None, alias="X-Razorpay-Signature"),
    event_id: str | None = Header(default=None, alias="X-Razorpay-Event-Id"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Dedicated webhook endpoint for Razorpay Subscription events."""
    raw_body = await request.body()
    if len(raw_body) > 1024 * 1024:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Payload exceeds 1 MB.")

    if not razorpay_gateway.verify_webhook_signature(raw_body, signature):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook signature.")

    if not event_id or len(event_id) > 128:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A valid event ID is required.")

    try:
        event = json.loads(raw_body)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload.") from exc

    if not isinstance(event, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Payload must be a JSON object.")

    # Dedupe using RazorpayEventORM
    tenant_id = current_tenant_id.get()
    db.add(RazorpayEventORM(
        tenant_id=tenant_id,
        event_id=event_id,
        event_type=event.get("event", "unknown"),
    ))
    try:
        db.flush()
        db.commit()
    except IntegrityError:
        db.rollback()
        return {"status": "already_processed", "event_id": event_id}

    return process_subscription_webhook_payload(db, event, event_id)
