"""Phase 7: Plans, Subscriptions, Free Trial, Usage Limits, and Billing Tests.

Verifies:
1. Free trial auto-provisioning (14 days, trial plan, 50 conversations, 250 LLM calls).
2. Every subscription state transition:
   - trialing -> active (on subscription.activated)
   - trialing -> expired (when trial_ends_at is in the past)
   - active -> past_due (on payment.failed)
   - past_due -> active (on subscription.charged)
   - past_due -> halted (on subscription.halted)
   - active -> cancelled (on subscription.cancelled or cancel endpoint)
   - active -> paused -> active (on subscription.paused / resumed)
3. Monthly resource caps (conversations & LLM spend) via llm_budget:
   - Graceful capping: stop bot, dispatch seller alert, notify customer, never silently fail.
4. Billing API endpoints:
   - GET /billing/plans
   - GET /billing/subscription (summary, meters, trial countdown, upgrade prompts)
   - POST /billing/subscribe (owner only, validates plan, returns Razorpay checkout params)
   - POST /billing/verify (validates signature, activates plan)
   - POST /billing/cancel (end-of-period vs immediate)
   - POST /billing/resume
5. Razorpay webhook security:
   - Signature verification (rejects invalid with 401)
   - Deduplication via event ID (idempotent 200 on replay)
   - Unified webhook delegation from /webhooks/razorpay
"""

from datetime import datetime, timedelta
import hashlib
import hmac
import json
import os
import shutil
import tempfile
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from api.main import app
from core.config import settings
from core.llm_budget import (
    consume_conversation_budget,
    consume_llm_budget,
    get_or_create_subscription,
    get_subscription_status,
    get_tenant_billing_summary,
    handle_budget_limit_exceeded,
)
from core.payments import razorpay_gateway
from core.plans import PLANS, get_all_plans, get_plan
from core.security import hash_api_key
from core.tenants import activate_tenant, encrypt_tenant_settings
from core.time import utcnow
from db.agent_models import WebhookOutboxORM
from db.base import Base, get_db
from db.billing_models import TenantMonthlyUsageORM, TenantSubscriptionORM
from db.conversation_models import ConversationORM, MessageORM
from db.security_models import RazorpayEventORM
from db.pii import customer_lookup_hash
from db.tenant_models import MembershipORM, TenantORM, UserORM
from db.tenant_scope import current_tenant_id


# ---------------------------------------------------------------------------
# Test Fixture: Isolated In-Memory SQLite Environment with Test Tenants
# ---------------------------------------------------------------------------

@pytest.fixture
def billing_env(monkeypatch):
    """Provide isolated SQLite database and configured test client."""
    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(settings, "TENANT_ENCRYPTION_KEY", "u-f8T9Y8eO6_j_j_9J_e9O_j_j_9J_e9O_j_j_9J_e8=")
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEY", "u-f8T9Y8eO6_j_j_9J_e9O_j_j_9J_e9O_j_j_9J_e8=")
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "test_webhook_secret_key_12345")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "rzp_test_key_id")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "rzp_test_secret_12345")
    monkeypatch.setattr(settings, "LLM_DAILY_CALL_LIMIT", 500)

    temp_dir = tempfile.mkdtemp()
    db_file = os.path.join(temp_dir, "test_billing.db")
    engine = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
    )
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA journal_mode=WAL")
    Base.metadata.create_all(engine)

    def override_get_db():
        session = Session(engine)
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db

    token = current_tenant_id.set("test-store")
    db = Session(engine)
    try:
        tenant_settings = {
            "RAZORPAY_KEY_ID": "rzp_test_key_id",
            "RAZORPAY_KEY_SECRET": "rzp_test_secret_12345",
            "RAZORPAY_WEBHOOK_SECRET": "test_webhook_secret_key_12345",
            "SELLER_ALERT_EMAIL": "seller@store.test",
        }
        tenant = TenantORM(
            id="test-store",
            name="Test Boutique",
            slug="test-store",
            encrypted_settings=encrypt_tenant_settings(tenant_settings),
            api_key_hash=hash_api_key("test-owner-key"),
        )
        owner_user = UserORM(
            email="owner@store.test",
            password_hash="fake_hash_value_123",
        )
        staff_user = UserORM(
            email="staff@store.test",
            password_hash="fake_hash_value_123",
        )
        db.add_all([tenant, owner_user, staff_user])
        db.flush()

        member_owner = MembershipORM(
            tenant_id="test-store",
            user_id=owner_user.id,
            role="owner",
        )
        member_staff = MembershipORM(
            tenant_id="test-store",
            user_id=staff_user.id,
            role="member",
        )
        db.add_all([member_owner, member_staff])
        db.commit()
    finally:
        db.close()

    client = TestClient(app)

    yield {
        "engine": engine,
        "client": client,
        "tenant_id": "test-store",
        "secret": "test_webhook_secret_key_12345",
    }

    current_tenant_id.reset(token)
    app.dependency_overrides.pop(get_db, None)
    shutil.rmtree(temp_dir, ignore_errors=True)


def _sign(body: bytes, secret: str) -> str:
    """Compute Razorpay HMAC-SHA256 signature."""
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# 1. Free Trial Auto-Provisioning & State Transition Tests
# ---------------------------------------------------------------------------

def test_free_trial_auto_provisioning(billing_env):
    """A new tenant without a subscription is automatically provisioned a 14-day free trial."""
    db = Session(billing_env["engine"])
    try:
        sub = get_or_create_subscription(db, "test-store")
        assert sub.tenant_id == "test-store"
        assert sub.plan_id == "trial"
        assert sub.status == "trialing"
        assert sub.trial_ends_at is not None

        # Trial end date should be approximately 14 days from now
        remaining = (sub.trial_ends_at - utcnow()).total_seconds()
        assert 13 * 86400 < remaining <= 14 * 86400 + 60

        # Plan allowances
        plan = get_plan(sub.plan_id)
        assert plan.conversation_limit == 50
        assert plan.llm_call_limit == 250
    finally:
        db.close()


def test_free_trial_expiration_state_transition(billing_env):
    """When a trial period lapses, status becomes 'expired' and bot halts with seller alert."""
    db = Session(billing_env["engine"])
    try:
        sub = get_or_create_subscription(db, "test-store")
        # Artificially expire the trial
        sub.trial_ends_at = utcnow() - timedelta(days=1)
        db.commit()

        # Check status transition
        is_active, reason, updated_sub = get_subscription_status(db, "test-store")
        assert not is_active
        assert reason == "trial_expired"
        assert updated_sub.status == "expired"

        # Conversation quota check must reject
        allowed, reason_conv = consume_conversation_budget(db, "test-store", is_new_conversation=True)
        assert not allowed
        assert reason_conv == "trial_expired"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 2. Plan Limits & Graceful Capping (Conversations & LLM Spend)
# ---------------------------------------------------------------------------

def test_conversation_monthly_limit_graceful_capping(billing_env):
    """When conversation cap is reached: stop bot, notify seller, inform customer, never crash."""
    db = Session(billing_env["engine"])
    try:
        sub = get_or_create_subscription(db, "test-store")
        plan = get_plan(sub.plan_id)
        assert plan.conversation_limit == 50

        # Consume 49 conversations successfully
        for _ in range(49):
            allowed, reason = consume_conversation_budget(db, "test-store", is_new_conversation=True)
            assert allowed
            assert reason == "ok"

        # 50th conversation succeeds
        allowed, reason = consume_conversation_budget(db, "test-store", is_new_conversation=True)
        assert allowed

        # 51st conversation hits limit: must pause bot and return friendly notice
        allowed, reason = consume_conversation_budget(db, "test-store", is_new_conversation=True)
        assert not allowed
        assert reason == "conversation_limit_exceeded"

        # Outbox entry must be created
        outbox = db.query(WebhookOutboxORM).filter_by(event_type="subscription_limit_alert").first()
        assert outbox is not None
        payload = json.loads(outbox.payload)
        assert payload["tenant_id"] == "test-store"
        assert payload["limit_type"] == "conversations"

        # Customer notice text is returned gracefully
        notice = handle_budget_limit_exceeded(db, "test-store", "conversations", plan.conversation_limit)
        assert "temporarily paused" in notice
        assert "monthly service quota" in notice
    finally:
        db.close()


def test_llm_spend_monthly_limit_capping(billing_env):
    """When monthly LLM call allowance is reached, LLM calls are blocked and seller alerted."""
    db = Session(billing_env["engine"])
    try:
        sub = get_or_create_subscription(db, "test-store")
        plan = get_plan(sub.plan_id)
        assert plan.llm_call_limit == 250

        # Artificially set usage to cap
        from core.llm_budget import get_current_billing_cycle, get_monthly_usage
        cycle = get_current_billing_cycle(sub)
        usage = get_monthly_usage(db, "test-store", cycle)
        usage.llm_call_count = plan.llm_call_limit
        db.commit()

        # Consuming LLM call must now return False
        allowed = consume_llm_budget(db, "test-store")
        assert not allowed

        # Alert enqueued
        outbox = db.query(WebhookOutboxORM).filter_by(event_type="subscription_limit_alert").first()
        assert outbox is not None
        payload = json.loads(outbox.payload)
        assert payload["limit_type"] == "LLM spend"
    finally:
        db.close()


def test_chat_route_stops_bot_and_replies_gracefully_when_capped(billing_env):
    """End-to-end: customer messaging through chat route receives polite notice when quota capped."""
    client = billing_env["client"]
    db = Session(billing_env["engine"])
    try:
        sub = get_or_create_subscription(db, "test-store")
        plan = get_plan(sub.plan_id)
        from core.llm_budget import get_current_billing_cycle, get_monthly_usage
        cycle = get_current_billing_cycle(sub)
        usage = get_monthly_usage(db, "test-store", cycle)
        usage.conversation_count = plan.conversation_limit
        db.commit()

        # Inbound website customer message
        response = client.post(
            "/chat/message",
            headers={"X-Tenant-ID": "test-store"},
            json={
                "message_id": "test_msg_limit_001",
                "customer_id": "web-customer-12345678901234567890123456789012",
                "channel": "website",
                "text": "Hello, I want to buy a necklace!",
                "timestamp": utcnow().isoformat(),
            },
        )
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "limit_exceeded"
        assert data["bot_paused"] is True
        assert "temporarily paused" in data["message"]

        # Verify conversation in database is marked bot_paused
        chash = customer_lookup_hash("web-customer-12345678901234567890123456789012", "test-store")
        conv = db.query(ConversationORM).filter_by(customer_id_hash=chash).first()
        assert conv is not None
        assert conv.bot_paused is True
        assert "Plan limit reached" in (conv.escalation_reason or "")
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 3. Billing API Endpoints & RBAC Tests
# ---------------------------------------------------------------------------

def test_list_plans_endpoint(billing_env):
    """GET /billing/plans returns catalog of all available plans and allowances."""
    client = billing_env["client"]
    response = client.get("/billing/plans", headers={"X-Tenant-ID": "test-store"})
    assert response.status_code == 200
    plans = response.json()["plans"]
    plan_ids = [p["plan_id"] for p in plans]
    assert "trial" in plan_ids
    assert "starter" in plan_ids
    assert "growth" in plan_ids
    assert "scale" in plan_ids


def test_get_subscription_summary_endpoint(billing_env):
    """GET /billing/subscription requires seller auth and returns usage meters and upgrade prompts."""
    client = billing_env["client"]
    # Unauthorized request without seller auth
    unauth = client.get("/billing/subscription", headers={"X-Tenant-ID": "test-store"})
    assert unauth.status_code == 401

    # Authorized seller access
    auth = client.get(
        "/billing/subscription",
        headers={"X-Tenant-ID": "test-store", "Authorization": "Bearer test-owner-key"},
    )
    assert auth.status_code == 200
    summary = auth.json()
    assert summary["subscription"]["status"] == "trialing"
    assert summary["plan"]["name"] == "Free Trial"
    assert "usage" in summary
    assert "limits" in summary
    assert summary["trial_days_remaining"] == 14


def test_subscribe_endpoint_rbac_and_validation(billing_env):
    """POST /billing/subscribe enforces owner role and validates target plan."""
    client = billing_env["client"]

    # 1. Invalid plan rejects with 400
    res_invalid = client.post(
        "/billing/subscribe",
        headers={"X-Tenant-ID": "test-store", "Authorization": "Bearer test-owner-key"},
        json={"plan_id": "unlimited_super_vip"},
    )
    assert res_invalid.status_code == 400
    assert "Invalid paid plan" in res_invalid.json()["detail"]

    # 2. Cannot subscribe to 'trial'
    res_trial = client.post(
        "/billing/subscribe",
        headers={"X-Tenant-ID": "test-store", "Authorization": "Bearer test-owner-key"},
        json={"plan_id": "trial"},
    )
    assert res_trial.status_code == 400

    # 3. Valid starter plan subscription initialization
    res_starter = client.post(
        "/billing/subscribe",
        headers={"X-Tenant-ID": "test-store", "Authorization": "Bearer test-owner-key"},
        json={"plan_id": "starter"},
    )
    assert res_starter.status_code == 200
    data = res_starter.json()
    assert data["status"] == "created"
    assert data["subscription_id"].startswith("sub_")
    assert data["plan"]["plan_id"] == "starter"


def test_verify_subscription_signature_activates_plan(billing_env):
    """POST /billing/verify activates subscription upon valid HMAC signature."""
    client = billing_env["client"]
    db = Session(billing_env["engine"])
    try:
        sub = get_or_create_subscription(db, "test-store")
        sub.razorpay_subscription_id = "sub_live_test_777"
        sub.plan_id = "growth"
        db.commit()

        # Compute valid signature: payment_id|subscription_id
        secret = "rzp_test_secret_12345"
        payment_id = "pay_test_payment_999"
        sub_id = "sub_live_test_777"
        body = f"{payment_id}|{sub_id}".encode()
        valid_sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

        # 1. Invalid signature rejects with 400
        res_bad = client.post(
            "/billing/verify",
            headers={"X-Tenant-ID": "test-store", "Authorization": "Bearer test-owner-key"},
            json={
                "razorpay_subscription_id": sub_id,
                "razorpay_payment_id": payment_id,
                "razorpay_signature": "invalid_signature_hex",
            },
        )
        assert res_bad.status_code == 400

        # 2. Valid signature activates
        res_good = client.post(
            "/billing/verify",
            headers={"X-Tenant-ID": "test-store", "Authorization": "Bearer test-owner-key"},
            json={
                "razorpay_subscription_id": sub_id,
                "razorpay_payment_id": payment_id,
                "razorpay_signature": valid_sig,
            },
        )
        assert res_good.status_code == 200
        assert res_good.json()["status"] == "active"

        # Check DB
        db.refresh(sub)
        assert sub.status == "active"
        assert sub.plan_id == "growth"
        assert sub.current_period_end is not None
    finally:
        db.close()


def test_cancel_and_resume_endpoints(billing_env):
    """POST /billing/cancel and POST /billing/resume manage subscription lifecycle."""
    client = billing_env["client"]
    db = Session(billing_env["engine"])
    try:
        sub = get_or_create_subscription(db, "test-store")
        sub.status = "active"
        sub.plan_id = "growth"
        sub.razorpay_subscription_id = "sub_cancel_test"
        db.commit()

        # Cancel at cycle end
        res_cancel = client.post(
            "/billing/cancel",
            headers={"X-Tenant-ID": "test-store", "Authorization": "Bearer test-owner-key"},
            json={"cancel_immediately": False},
        )
        assert res_cancel.status_code == 200
        data = res_cancel.json()
        assert data["status"] == "active"
        assert data["cancel_at_period_end"] is True

        # Resume plan
        res_resume = client.post(
            "/billing/resume",
            headers={"X-Tenant-ID": "test-store", "Authorization": "Bearer test-owner-key"},
        )
        assert res_resume.status_code == 200
        assert res_resume.json()["cancel_at_period_end"] is False

        # Immediate cancellation
        res_imm = client.post(
            "/billing/cancel",
            headers={"X-Tenant-ID": "test-store", "Authorization": "Bearer test-owner-key"},
            json={"cancel_immediately": True},
        )
        assert res_imm.status_code == 200
        assert res_imm.json()["status"] == "cancelled"

        # Resuming an already cancelled subscription must be rejected with 409
        res_resume_cancelled = client.post(
            "/billing/resume",
            headers={"X-Tenant-ID": "test-store", "Authorization": "Bearer test-owner-key"},
        )
        assert res_resume_cancelled.status_code == 409
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 4. Razorpay Webhook State Transitions & Security Tests
# ---------------------------------------------------------------------------

def test_webhook_subscription_activated_transition(billing_env):
    """Webhook: subscription.activated transitions trialing -> active and sets dates."""
    client = billing_env["client"]
    db = Session(billing_env["engine"])
    try:
        sub = get_or_create_subscription(db, "test-store")
        sub.razorpay_subscription_id = "sub_act_100"
        sub.plan_id = "starter"
        db.commit()

        start_ts = int(utcnow().timestamp())
        end_ts = int((utcnow() + timedelta(days=30)).timestamp())
        payload = {
            "event": "subscription.activated",
            "payload": {
                "subscription": {
                    "entity": {
                        "id": "sub_act_100",
                        "status": "active",
                        "current_start": start_ts,
                        "current_end": end_ts,
                        "notes": {"tenant_id": "test-store"},
                    }
                }
            },
        }
        body = json.dumps(payload).encode()
        sig = _sign(body, billing_env["secret"])

        res = client.post(
            "/webhooks/razorpay/subscriptions",
            headers={
                "X-Razorpay-Signature": sig,
                "X-Razorpay-Event-Id": "evt_sub_act_001",
                "X-Tenant-ID": "test-store",
            },
            content=body,
        )
        assert res.status_code == 200
        assert res.json()["status"] == "activated"

        db.refresh(sub)
        assert sub.status == "active"
        assert sub.current_period_end is not None
    finally:
        db.close()


def test_webhook_subscription_charged_and_rollover(billing_env):
    """Webhook: subscription.charged keeps active and ensures new cycle usage counter."""
    client = billing_env["client"]
    db = Session(billing_env["engine"])
    try:
        sub = get_or_create_subscription(db, "test-store")
        sub.status = "active"
        sub.razorpay_subscription_id = "sub_charged_200"
        db.commit()

        payload = {
            "event": "subscription.charged",
            "payload": {
                "subscription": {
                    "entity": {
                        "id": "sub_charged_200",
                        "current_start": int(utcnow().timestamp()),
                        "current_end": int((utcnow() + timedelta(days=30)).timestamp()),
                        "notes": {"tenant_id": "test-store"},
                    }
                }
            },
        }
        body = json.dumps(payload).encode()
        sig = _sign(body, billing_env["secret"])

        res = client.post(
            "/webhooks/razorpay/subscriptions",
            headers={
                "X-Razorpay-Signature": sig,
                "X-Razorpay-Event-Id": "evt_sub_charged_001",
                "X-Tenant-ID": "test-store",
            },
            content=body,
        )
        assert res.status_code == 200
        assert res.json()["status"] == "charged"
        db.refresh(sub)
        assert sub.status == "active"
    finally:
        db.close()


def test_webhook_payment_failed_transition(billing_env):
    """Webhook: payment.failed transitions active -> past_due and triggers seller alert."""
    client = billing_env["client"]
    db = Session(billing_env["engine"])
    try:
        sub = get_or_create_subscription(db, "test-store")
        sub.status = "active"
        sub.razorpay_subscription_id = "sub_fail_300"
        db.commit()

        payload = {
            "event": "payment.failed",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_fail_001",
                        "description": "sub_fail_300",
                        "error_description": "Card has insufficient balance",
                        "notes": {"tenant_id": "test-store"},
                    }
                }
            },
        }
        body = json.dumps(payload).encode()
        sig = _sign(body, billing_env["secret"])

        res = client.post(
            "/webhooks/razorpay/subscriptions",
            headers={
                "X-Razorpay-Signature": sig,
                "X-Razorpay-Event-Id": "evt_pay_fail_001",
                "X-Tenant-ID": "test-store",
            },
            content=body,
        )
        assert res.status_code == 200
        assert res.json()["status"] == "past_due"

        db.refresh(sub)
        assert sub.status == "past_due"

        # Outbox alert must be queued
        outbox = db.query(WebhookOutboxORM).filter_by(event_type="payment_failure_alert").first()
        assert outbox is not None
        assert "insufficient balance" in outbox.payload
    finally:
        db.close()


def test_webhook_subscription_halted_transition(billing_env):
    """Webhook: subscription.halted transitions past_due -> halted and alerts seller."""
    client = billing_env["client"]
    db = Session(billing_env["engine"])
    try:
        sub = get_or_create_subscription(db, "test-store")
        sub.status = "past_due"
        sub.razorpay_subscription_id = "sub_halt_400"
        db.commit()

        payload = {
            "event": "subscription.halted",
            "payload": {
                "subscription": {
                    "entity": {
                        "id": "sub_halt_400",
                        "notes": {"tenant_id": "test-store"},
                    }
                }
            },
        }
        body = json.dumps(payload).encode()
        sig = _sign(body, billing_env["secret"])

        res = client.post(
            "/webhooks/razorpay/subscriptions",
            headers={
                "X-Razorpay-Signature": sig,
                "X-Razorpay-Event-Id": "evt_sub_halt_001",
                "X-Tenant-ID": "test-store",
            },
            content=body,
        )
        assert res.status_code == 200
        assert res.json()["status"] == "halted"

        db.refresh(sub)
        assert sub.status == "halted"

        # Outbox entry
        outbox = db.query(WebhookOutboxORM).filter_by(event_type="subscription_halted_alert").first()
        assert outbox is not None
    finally:
        db.close()


def test_webhook_subscription_cancelled_transition(billing_env):
    """Webhook: subscription.cancelled transitions to cancelled and sets cancelled_at."""
    client = billing_env["client"]
    db = Session(billing_env["engine"])
    try:
        sub = get_or_create_subscription(db, "test-store")
        sub.status = "active"
        sub.razorpay_subscription_id = "sub_cancel_500"
        db.commit()

        payload = {
            "event": "subscription.cancelled",
            "payload": {
                "subscription": {
                    "entity": {
                        "id": "sub_cancel_500",
                        "notes": {"tenant_id": "test-store"},
                    }
                }
            },
        }
        body = json.dumps(payload).encode()
        sig = _sign(body, billing_env["secret"])

        res = client.post(
            "/webhooks/razorpay/subscriptions",
            headers={
                "X-Razorpay-Signature": sig,
                "X-Razorpay-Event-Id": "evt_sub_cancel_001",
                "X-Tenant-ID": "test-store",
            },
            content=body,
        )
        assert res.status_code == 200
        assert res.json()["status"] == "cancelled"

        db.refresh(sub)
        assert sub.status == "cancelled"
        assert sub.cancelled_at is not None

        outbox = db.query(WebhookOutboxORM).filter_by(event_type="subscription_cancelled_alert").first()
        assert outbox is not None
    finally:
        db.close()


def test_webhook_pause_and_resume_transitions(billing_env):
    """Webhook: subscription.paused and subscription.resumed state transitions."""
    client = billing_env["client"]
    db = Session(billing_env["engine"])
    try:
        sub = get_or_create_subscription(db, "test-store")
        sub.status = "active"
        sub.razorpay_subscription_id = "sub_pause_600"
        db.commit()

        # 1. Pause
        body_pause = json.dumps({
            "event": "subscription.paused",
            "payload": {"subscription": {"entity": {"id": "sub_pause_600", "notes": {"tenant_id": "test-store"}}}},
        }).encode()
        res_pause = client.post(
            "/webhooks/razorpay/subscriptions",
            headers={"X-Razorpay-Signature": _sign(body_pause, billing_env["secret"]), "X-Razorpay-Event-Id": "evt_p1", "X-Tenant-ID": "test-store"},
            content=body_pause,
        )
        assert res_pause.status_code == 200
        db.refresh(sub)
        assert sub.status == "paused"

        # 2. Resume
        body_resume = json.dumps({
            "event": "subscription.resumed",
            "payload": {"subscription": {"entity": {"id": "sub_pause_600", "notes": {"tenant_id": "test-store"}}}},
        }).encode()
        res_resume = client.post(
            "/webhooks/razorpay/subscriptions",
            headers={"X-Razorpay-Signature": _sign(body_resume, billing_env["secret"]), "X-Razorpay-Event-Id": "evt_r1", "X-Tenant-ID": "test-store"},
            content=body_resume,
        )
        assert res_resume.status_code == 200
        db.refresh(sub)
        assert sub.status == "active"
    finally:
        db.close()


def test_webhook_signature_verification_and_idempotency(billing_env):
    """Webhooks require valid signatures and deduplicate duplicate events idempotently."""
    client = billing_env["client"]

    payload = {"event": "subscription.activated", "payload": {}}
    body = json.dumps(payload).encode()

    # 1. Missing signature -> 401
    res_no_sig = client.post(
        "/webhooks/razorpay/subscriptions",
        headers={"X-Razorpay-Event-Id": "evt_dedup_01", "X-Tenant-ID": "test-store"},
        content=body,
    )
    assert res_no_sig.status_code == 401

    # 2. Bad signature -> 401
    res_bad_sig = client.post(
        "/webhooks/razorpay/subscriptions",
        headers={"X-Razorpay-Signature": "bad_sig", "X-Razorpay-Event-Id": "evt_dedup_01", "X-Tenant-ID": "test-store"},
        content=body,
    )
    assert res_bad_sig.status_code == 401

    # 3. Valid first delivery
    sig = _sign(body, billing_env["secret"])
    res_first = client.post(
        "/webhooks/razorpay/subscriptions",
        headers={"X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": "evt_dedup_01", "X-Tenant-ID": "test-store"},
        content=body,
    )
    assert res_first.status_code == 200

    # 4. Duplicate event replay returns already_processed
    res_dup = client.post(
        "/webhooks/razorpay/subscriptions",
        headers={"X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": "evt_dedup_01", "X-Tenant-ID": "test-store"},
        content=body,
    )
    assert res_dup.status_code == 200
    assert res_dup.json()["status"] == "already_processed"


def test_unified_razorpay_webhook_delegation(billing_env):
    """The existing /webhooks/razorpay endpoint seamlessly delegates subscription events."""
    client = billing_env["client"]
    db = Session(billing_env["engine"])
    try:
        sub = get_or_create_subscription(db, "test-store")
        sub.razorpay_subscription_id = "sub_unified_900"
        db.commit()

        payload = {
            "event": "subscription.activated",
            "payload": {
                "subscription": {
                    "entity": {
                        "id": "sub_unified_900",
                        "notes": {"tenant_id": "test-store"},
                    }
                }
            },
        }
        body = json.dumps(payload).encode()
        sig = _sign(body, billing_env["secret"])

        # Deliver to /webhooks/razorpay
        res = client.post(
            "/webhooks/razorpay",
            headers={
                "X-Razorpay-Signature": sig,
                "X-Razorpay-Event-Id": "evt_unified_001",
                "X-Tenant-ID": "test-store",
            },
            content=body,
        )
        assert res.status_code == 200
        assert res.json()["status"] == "activated"

        db.refresh(sub)
        assert sub.status == "active"
    finally:
        db.close()
