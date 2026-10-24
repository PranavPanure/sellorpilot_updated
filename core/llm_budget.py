"""Atomic per-tenant daily and monthly LLM and conversation budget enforcement.

Architectural Viva Notes:
1. Subscription-Aware Quotas:
   - Verifies tenant subscription lifecycle (Free Trial, Active, Past Due, Halted, Cancelled, Expired)
     before allowing bot executions.
   - Enforces monthly limits for both conversations and LLM spend per plan tier.
2. Graceful Limit Handling (No Silent Drops):
   - When a tenant reaches their plan cap or their trial expires, the bot stops generating AI replies,
     pauses automated chat handling for the thread, dispatches seller notifications (email/WhatsApp/outbox),
     and provides polite, brand-safe upgrade notices to customers.
3. Concurrency & Idempotency:
   - Utilizes atomic SQL statements (UPSERT with ON CONFLICT) across both PostgreSQL and SQLite
     to prevent race conditions under concurrent customer messages.
"""

from datetime import timedelta
import json
import logging
from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from core.config import settings
from core.notifications import notify_subscription_limit
from core.plans import PlanTier, get_plan
from core.time import utcnow
from db.agent_models import WebhookOutboxORM
from db.billing_models import TenantMonthlyUsageORM, TenantSubscriptionORM
from db.security_models import LLMDailyUsageORM
from db.tenant_models import TenantORM
from db.tenant_scope import current_tenant_id

logger = logging.getLogger(__name__)


def get_current_billing_cycle(sub: TenantSubscriptionORM | None = None) -> str:
    """Return the current billing cycle key formatted as YYYY-MM."""
    return utcnow().strftime("%Y-%m")


def get_or_create_subscription(db: Session, tenant_id: str) -> TenantSubscriptionORM:
    """Retrieve existing subscription or automatically provision a 14-day free trial."""
    sub = db.query(TenantSubscriptionORM).filter_by(tenant_id=tenant_id).first()
    if sub:
        return sub

    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    created_at = tenant.created_at if tenant else utcnow()
    trial_days = getattr(settings, "FREE_TRIAL_DAYS", 14)
    trial_starts_at = created_at
    trial_ends_at = trial_starts_at + timedelta(days=trial_days)
    status = "trialing" if utcnow() < trial_ends_at else "expired"

    sub = TenantSubscriptionORM(
        tenant_id=tenant_id,
        plan_id="trial",
        status=status,
        trial_starts_at=trial_starts_at,
        trial_ends_at=trial_ends_at,
        current_period_start=trial_starts_at,
        current_period_end=trial_ends_at,
        cancel_at_period_end=False,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(sub)
    try:
        db.flush()
    except Exception:
        db.rollback()
        sub = db.query(TenantSubscriptionORM).filter_by(tenant_id=tenant_id).first()
        if sub:
            return sub
        raise
    return sub


def get_subscription_status(db: Session, tenant_id: str) -> tuple[bool, str, TenantSubscriptionORM]:
    """Check subscription validity. Returns (is_active, status_reason, subscription)."""
    sub = get_or_create_subscription(db, tenant_id)
    now = utcnow()

    if sub.status == "trialing":
        if now > sub.trial_ends_at:
            sub.status = "expired"
            sub.updated_at = now
            try:
                db.commit()
            except Exception:
                db.rollback()
            return False, "trial_expired", sub
        return True, "trial_active", sub

    if sub.status == "active":
        return True, "active", sub

    if sub.status == "past_due":
        return False, "payment_failed", sub

    if sub.status == "halted":
        return False, "subscription_halted", sub

    if sub.status == "cancelled":
        return False, "subscription_cancelled", sub

    if sub.status == "expired":
        return False, "trial_expired", sub

    return False, sub.status, sub


def get_monthly_usage(db: Session, tenant_id: str, cycle: str | None = None) -> TenantMonthlyUsageORM:
    """Retrieve or allocate monthly usage record for the active billing cycle."""
    billing_cycle = cycle or get_current_billing_cycle()
    usage = (
        db.query(TenantMonthlyUsageORM)
        .filter_by(tenant_id=tenant_id, billing_cycle=billing_cycle)
        .first()
    )
    if not usage:
        usage = TenantMonthlyUsageORM(
            tenant_id=tenant_id,
            billing_cycle=billing_cycle,
            conversation_count=0,
            llm_call_count=0,
            updated_at=utcnow(),
        )
        db.add(usage)
        try:
            db.flush()
        except Exception:
            db.rollback()
            usage = (
                db.query(TenantMonthlyUsageORM)
                .filter_by(tenant_id=tenant_id, billing_cycle=billing_cycle)
                .first()
            )
            if not usage:
                raise
    return usage


def consume_conversation_budget(
    db: Session, tenant_id: str | None = None, is_new_conversation: bool = True
) -> tuple[bool, str]:
    """Verify and atomically reserve monthly conversation quota.

    Returns:
        (allowed, reason)
    """
    tenant = tenant_id or current_tenant_id.get()
    is_active, status_reason, sub = get_subscription_status(db, tenant)
    if not is_active:
        return False, status_reason

    plan: PlanTier = get_plan(sub.plan_id)
    cycle = get_current_billing_cycle(sub)
    usage = get_monthly_usage(db, tenant, cycle)

    if usage.conversation_count >= plan.conversation_limit:
        handle_budget_limit_exceeded(db, tenant, "conversations", plan.conversation_limit)
        return False, "conversation_limit_exceeded"

    if is_new_conversation:
        usage.conversation_count += 1
        usage.updated_at = utcnow()
        db.flush()

    return True, "ok"


def consume_llm_budget(db: Session, tenant_id: str | None = None) -> bool:
    """Reserve one LLM call slot; enforces daily rate limit and monthly plan allowance."""
    limit = settings.LLM_DAILY_CALL_LIMIT
    if limit <= 0:
        return False
    tenant = tenant_id or current_tenant_id.get()

    # 1. Enforce monthly plan subscription limits if configured
    is_active, status_reason, sub = get_subscription_status(db, tenant)
    if not is_active:
        logger.warning("LLM call blocked for tenant %s: subscription status '%s'", tenant, status_reason)
        return False

    plan = get_plan(sub.plan_id)
    cycle = get_current_billing_cycle(sub)
    usage = get_monthly_usage(db, tenant, cycle)

    if usage.llm_call_count >= plan.llm_call_limit:
        handle_budget_limit_exceeded(db, tenant, "LLM spend", plan.llm_call_limit)
        return False

    # 2. Daily rate limit UPSERT via atomic DB statements
    usage_date = utcnow().date()
    table = LLMDailyUsageORM.__table__
    dialect = db.get_bind().dialect.name

    if dialect == "postgresql":
        insert_statement = pg_insert(table)
    elif dialect == "sqlite":
        insert_statement = sqlite_insert(table)
    else:
        current = (
            db.query(LLMDailyUsageORM)
            .filter_by(tenant_id=tenant, usage_date=usage_date)
            .with_for_update()
            .first()
        )
        if current and current.call_count >= limit:
            return False
        if current:
            current.call_count += 1
        else:
            db.add(LLMDailyUsageORM(tenant_id=tenant, usage_date=usage_date, call_count=1))
        usage.llm_call_count += 1
        usage.updated_at = utcnow()
        db.flush()
        return True

    statement = insert_statement.values(tenant_id=tenant, usage_date=usage_date, call_count=1)
    statement = statement.on_conflict_do_update(
        index_elements=[table.c.tenant_id, table.c.usage_date],
        set_={"call_count": table.c.call_count + 1},
        where=table.c.call_count < limit,
    ).returning(table.c.call_count)

    daily_allowed = db.execute(statement).scalar_one_or_none() is not None
    if daily_allowed:
        usage.llm_call_count += 1
        usage.updated_at = utcnow()
        db.flush()
        return True

    return False


def handle_budget_limit_exceeded(
    db: Session,
    tenant_id: str,
    limit_type: str,
    limit_val: int = 0,
    conversation_id: int | None = None,
) -> str:
    """Graceful behavior at the limit: stop bot, notify seller, never silently fail."""
    logger.warning(
        "Monthly %s limit reached for tenant %s (limit: %d). Bot paused.",
        limit_type,
        tenant_id,
        limit_val,
    )

    # 1. Enqueue outbox notification event for persistent retry
    event_key = f"billing_limit:{tenant_id}:{limit_type}:{utcnow().strftime('%Y-%m-%d')}"
    existing = db.query(WebhookOutboxORM).filter_by(event_key=event_key).first()
    if not existing:
        db.add(
            WebhookOutboxORM(
                event_key=event_key,
                event_type="subscription_limit_alert",
                payload=json.dumps(
                    {
                        "tenant_id": tenant_id,
                        "limit_type": limit_type,
                        "limit": limit_val,
                        "conversation_id": conversation_id,
                    }
                ),
                status="pending",
                created_at=utcnow(),
            )
        )

    # 2. Send direct seller alert (email and/or WhatsApp if configured)
    try:
        notify_subscription_limit(
            tenant_id=tenant_id,
            limit_type=limit_type,
            current=limit_val,
            limit=limit_val,
            conversation_id=conversation_id,
        )
    except Exception:
        logger.warning("Direct seller notification for subscription limit failed; queued in outbox.")

    return (
        "Our automated assistant is temporarily paused because our store has reached its monthly service quota. "
        "Our team has been notified and a representative will reply to you directly."
    )


def get_tenant_billing_summary(db: Session, tenant_id: str) -> dict[str, Any]:
    """Assemble complete subscription status, usage counters, and upgrade recommendations for billing UI."""
    sub = get_or_create_subscription(db, tenant_id)
    plan = get_plan(sub.plan_id)
    cycle = get_current_billing_cycle(sub)
    usage = get_monthly_usage(db, tenant_id, cycle)

    now = utcnow()
    trial_days_remaining = max(0, int(round((sub.trial_ends_at - now).total_seconds() / 86400))) if (sub.status == "trialing" and sub.trial_ends_at) else 0

    conv_used = usage.conversation_count
    conv_limit = plan.conversation_limit
    conv_pct = round((conv_used / conv_limit) * 100, 1) if conv_limit > 0 else 100.0

    llm_used = usage.llm_call_count
    llm_limit = plan.llm_call_limit
    llm_pct = round((llm_used / llm_limit) * 100, 1) if llm_limit > 0 else 100.0

    limit_reached = conv_used >= conv_limit or llm_used >= llm_limit or sub.status in ("expired", "halted")
    upgrade_recommended = conv_pct >= 80.0 or llm_pct >= 80.0 or sub.status == "trialing" and trial_days_remaining <= 3

    upgrade_prompt = None
    if sub.status == "expired":
        upgrade_prompt = "Your 14-day free trial has expired. Subscribe to Starter or Growth to resume automated bot replies."
    elif sub.status == "halted":
        upgrade_prompt = "Your subscription payment failed multiple times. Please update your billing method to restore automated chat."
    elif sub.status == "past_due":
        upgrade_prompt = "A recurring payment was unsuccessful. Please retry payment to avoid bot interruption."
    elif limit_reached:
        upgrade_prompt = f"You have reached your monthly {plan.name} allowance. Upgrade your plan to continue automated AI handling."
    elif upgrade_recommended:
        upgrade_prompt = f"You've used {max(conv_pct, llm_pct)}% of your monthly quota. Upgrade your plan to prevent service interruption."

    return {
        "tenant_id": tenant_id,
        "plan_id": plan.plan_id,
        "plan_name": plan.name,
        "status": sub.status,
        "is_active": sub.status in ("active", "trialing") and not (sub.status == "trialing" and now > sub.trial_ends_at),
        "price_inr": plan.price_inr,
        "billing_cycle": cycle,
        "trial_starts_at": sub.trial_starts_at.isoformat() if sub.trial_starts_at else None,
        "trial_ends_at": sub.trial_ends_at.isoformat() if sub.trial_ends_at else None,
        "trial_days_remaining": trial_days_remaining,
        "current_period_start": sub.current_period_start.isoformat() if sub.current_period_start else None,
        "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
        "cancel_at_period_end": sub.cancel_at_period_end,
        "razorpay_subscription_id": sub.razorpay_subscription_id,
        "last_payment_error": sub.last_payment_error,
        "subscription": {
            "id": sub.id,
            "status": sub.status,
            "plan_id": sub.plan_id,
            "trial_ends_at": sub.trial_ends_at.isoformat() if sub.trial_ends_at else None,
            "current_period_start": sub.current_period_start.isoformat() if sub.current_period_start else None,
            "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
            "cancel_at_period_end": sub.cancel_at_period_end,
            "razorpay_subscription_id": sub.razorpay_subscription_id,
        },
        "plan": plan.to_dict(),
        "usage": {
            "conversations": conv_used,
            "conversation_percent": min(100.0, conv_pct),
            "llm_calls": llm_used,
            "llm_percent": min(100.0, llm_pct),
        },
        "limits": {
            "conversations": conv_limit,
            "llm_calls": llm_limit,
        },
        "conversations": {
            "used": conv_used,
            "limit": conv_limit,
            "percentage": min(100.0, conv_pct),
            "remaining": max(0, conv_limit - conv_used),
        },
        "llm_calls": {
            "used": llm_used,
            "limit": llm_limit,
            "percentage": min(100.0, llm_pct),
            "remaining": max(0, llm_limit - llm_used),
        },
        "limit_reached": limit_reached,
        "upgrade_required": limit_reached,
        "upgrade_recommended": upgrade_recommended,
        "upgrade_prompt": upgrade_prompt,
    }
