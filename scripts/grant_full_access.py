"""Put a tenant on an active top-tier plan, and raise its members to owner.

A tenant with no subscription is auto-provisioned a 14-day trial by
core.llm_budget.get_or_create_subscription. When that trial lapses the status
becomes "expired", get_subscription_status returns False, and
consume_conversation_budget refuses every turn: the bot pauses itself and the
customer is told the seller will follow up. For a demo or a local instance that
is a dead stop with no way back through the UI, because paying needs live
Razorpay credentials.

This grants access directly. It is a local and demo tool: it bypasses billing,
so it refuses to touch a production instance unless --force is passed.

    python scripts/grant_full_access.py kashmir-artisans
    python scripts/grant_full_access.py kashmir-artisans --plan growth
    python scripts/grant_full_access.py --list

Status is set to "active", which get_subscription_status accepts without
consulting any date, so the grant does not lapse again on its own.
"""
from __future__ import annotations

import argparse
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import settings  # noqa: E402
from core.plans import PLANS  # noqa: E402
from core.time import utcnow  # noqa: E402
from db.base import SessionLocal  # noqa: E402
from db.billing_models import TenantSubscriptionORM  # noqa: E402
from db.conversation_models import ConversationORM  # noqa: E402
from db.tenant_scope import current_tenant_id  # noqa: E402
from db.tenant_models import MembershipORM, TenantORM  # noqa: E402

# api/routes_chat.py writes this prefix when the budget gate trips, then sets
# bot_paused. That check runs BEFORE the budget check on the next message, so
# restoring the plan alone leaves those conversations mute. Matching the prefix
# keeps us off conversations a person paused on purpose.
BUDGET_PAUSE_REASON = "Plan limit reached or subscription inactive"

# owner, not admin: ROLE_PERMISSIONS gives admin neither settings:manage,
# users:manage nor billing:manage, so "admin" is the lesser of the two.
FULL_ACCESS_ROLE = "owner"
DEFAULT_PLAN = "scale"
GRANT_YEARS = 10


def list_tenants() -> int:
    with SessionLocal() as db:
        tenants = db.query(TenantORM).order_by(TenantORM.id).all()
        if not tenants:
            print("No tenants found.")
            return 0
        print(f"{'TENANT':<28} {'PLAN':<10} {'STATUS':<12} NAME")
        for tenant in tenants:
            sub = db.query(TenantSubscriptionORM).filter_by(tenant_id=tenant.id).first()
            plan = sub.plan_id if sub else "-"
            status = sub.status if sub else "none"
            print(f"{tenant.id:<28} {plan:<10} {status:<12} {tenant.name}")
    return 0


def grant(tenant_id: str, plan_id: str, force: bool) -> int:
    if plan_id not in PLANS:
        print(f"Unknown plan '{plan_id}'. Choose from: {', '.join(PLANS)}")
        return 2

    if settings.APP_ENV == "production" and not force:
        print(
            "Refusing to run against a production instance: this bypasses billing.\n"
            "Pass --force if that is genuinely what you want."
        )
        return 2

    plan = PLANS[plan_id]
    now = utcnow()

    with SessionLocal() as db:
        tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
        if not tenant:
            print(f"No tenant '{tenant_id}'. Run with --list to see what exists.")
            return 1

        sub = db.query(TenantSubscriptionORM).filter_by(tenant_id=tenant_id).first()
        if sub:
            print(f"Before: plan={sub.plan_id} status={sub.status}")
        else:
            print("Before: no subscription row")
            sub = TenantSubscriptionORM(
                tenant_id=tenant_id,
                trial_starts_at=now,
                trial_ends_at=now + timedelta(days=365 * GRANT_YEARS),
                created_at=now,
            )
            db.add(sub)

        sub.plan_id = plan_id
        sub.status = "active"
        sub.current_period_start = now
        sub.current_period_end = now + timedelta(days=365 * GRANT_YEARS)
        sub.cancel_at_period_end = False
        sub.cancelled_at = None
        sub.halted_at = None
        sub.last_payment_error = None
        sub.updated_at = now

        promoted = []
        for membership in db.query(MembershipORM).filter_by(tenant_id=tenant_id).all():
            if membership.role != FULL_ACCESS_ROLE:
                promoted.append((membership.user_id, membership.role))
                membership.role = FULL_ACCESS_ROLE

        # ConversationORM carries TenantScopedMixin, so db/tenant_scope.py adds
        # "tenant_id == current_tenant_id.get()" to every query - and that
        # defaults to "default". Without this the filter below matches nothing
        # and the resume quietly does nothing at all.
        scope = current_tenant_id.set(tenant_id)
        resumed = (
            db.query(ConversationORM)
            .filter(
                ConversationORM.tenant_id == tenant_id,
                ConversationORM.bot_paused.is_(True),
                ConversationORM.escalation_reason.like(f"{BUDGET_PAUSE_REASON}%"),
            )
            .all()
        )
        for conversation in resumed:
            conversation.bot_paused = False
            conversation.escalation_reason = None
            conversation.updated_at = now

        # Reset only after the commit: db/tenant_scope.py validates writes at
        # flush time and rejects dirty rows whose tenant is not the current one.
        db.commit()
        current_tenant_id.reset(scope)

        print(f"After:  plan={sub.plan_id} status={sub.status}")
        print(f"        {plan.conversation_limit:,} conversations and "
              f"{plan.llm_call_limit:,} LLM calls per month")
        print(f"        active until {sub.current_period_end:%Y-%m-%d}")
        if promoted:
            for user_id, old in promoted:
                print(f"        user {user_id}: {old} -> {FULL_ACCESS_ROLE}")
        else:
            print(f"        every member already has the {FULL_ACCESS_ROLE} role")
        if resumed:
            print(f"        resumed {len(resumed)} conversation(s) the quota gate had paused")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("tenant_id", nargs="?", help="Tenant to grant access to.")
    parser.add_argument("--plan", default=DEFAULT_PLAN,
                        help=f"Plan tier to set (default: {DEFAULT_PLAN}).")
    parser.add_argument("--list", action="store_true",
                        help="Show every tenant with its plan and status, and exit.")
    parser.add_argument("--force", action="store_true",
                        help="Allow running against a production instance.")
    args = parser.parse_args()

    if args.list:
        return list_tenants()
    if not args.tenant_id:
        parser.error("give a tenant id, or --list")
    return grant(args.tenant_id, args.plan, args.force)


if __name__ == "__main__":
    raise SystemExit(main())
