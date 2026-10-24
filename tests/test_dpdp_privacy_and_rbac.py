"""Tests for India's DPDP Act 2023 compliance flows:
- Consent notice generation and presentation
- Customer consent opt-in and withdrawal lifecycle
- Customer data export and erasure with order anonymization
- Tenant data retention configuration and scheduled purge
- Unalterable audit trail logging and inspection
- Role-based access control (RBAC) across owner, admin, staff, and viewer roles
- WhatsApp approved template messages inside and outside the 24-hour window
"""
from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from api.main import app
from api.routes_chat import SellerReplyPayload, TemplateMessagePayload, send_seller_reply
from api.routes_privacy import (
    anonymize_expired_customer_data,
    erase_customer_data,
    export_customer_data,
    generate_dpdp_consent_notice,
    run_tenant_retention_purge,
)
from core.audit import log_audit_event
from core.config import settings
from core.security import (
    ROLE_PERMISSIONS,
    create_auth_session,
    has_permission,
    require_permission,
)
from core.time import utcnow
from db.base import Base, get_db
from db.conversation_models import (
    ConversationORM,
    CustomerConsentORM,
    MessageORM,
    OrderORM,
)
from db.pii import customer_lookup_hash
from db.security_models import AuditLogORM, TenantRetentionPolicyORM
from db.tenant_models import AuthSessionORM, MembershipORM, TenantORM, UserORM
from db.tenant_scope import current_tenant_id


# ==============================================================================
# FIXTURES
# ==============================================================================

@pytest.fixture
def dpdp_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = Session(engine)

    # Setup default test tenant
    tenant = TenantORM(
        id="test-store",
        slug="test-store",
        name="Test Artisans Store",
        encrypted_settings="",
        meta_phone_number_id="wa-phone-123",
        meta_page_id="ig-page-123",
    )
    session.add(tenant)

    # Setup test users for all RBAC roles
    users = {
        "owner": UserORM(email="owner@test.com", password_hash="hash1"),
        "admin": UserORM(email="admin@test.com", password_hash="hash2"),
        "staff": UserORM(email="staff@test.com", password_hash="hash3"),
        "viewer": UserORM(email="viewer@test.com", password_hash="hash4"),
    }
    for u in users.values():
        session.add(u)
    session.flush()

    for role, u in users.items():
        session.add(MembershipORM(tenant_id="test-store", user_id=u.id, role=role))
    session.commit()

    def override_get_db():
        yield session

    app.dependency_overrides[get_db] = override_get_db
    token = current_tenant_id.set("test-store")

    yield session, users

    current_tenant_id.reset(token)
    app.dependency_overrides.pop(get_db, None)
    session.close()
    engine.dispose()


@pytest.fixture
def client():
    return TestClient(app)


def _make_auth_headers(db: Session, user: UserORM, tenant_id: str = "test-store") -> dict[str, str]:
    token, csrf, _ = create_auth_session(db, tenant_id=tenant_id, user_id=user.id)
    db.commit()
    return {
        "X-Tenant-Id": tenant_id,
        "Cookie": f"seller_session={token}; seller_csrf={csrf}",
        "X-CSRF-Token": csrf,
    }


# ==============================================================================
# 1. CONSENT NOTICE & LIFECYCLE TESTS
# ==============================================================================

def test_consent_notice_generation():
    """Verify statutory DPDP notice has required data categories, purposes, and rights."""
    notice = generate_dpdp_consent_notice("Kashmir Crafts")
    assert notice["statutory_basis"] == "Digital Personal Data Protection Act, 2023 (Section 5 & Section 6 Notice)"
    assert notice["data_fiduciary"]["name"] == "Kashmir Crafts"
    assert "privacy-grievance@sellerpilot.ai" in notice["data_fiduciary"]["grievance_officer"]["email"]

    categories = [c["category"] for c in notice["personal_data_categories"]]
    assert "Identity & Contact Identifiers" in categories
    assert "Shipping & Fulfilment Details" in categories
    assert "Conversational & Support Transcripts" in categories
    assert "Transaction & Tax Invoicing Records" in categories

    rights = notice["data_principal_rights"]
    assert "right_of_access" in rights
    assert "right_to_erasure" in rights
    assert "right_to_grievance_redressal" in rights
    assert "hi" in notice["multilingual_summaries"]


def test_customer_consent_opt_in_and_withdrawal_api(dpdp_db, client):
    """Test customer consent grant and subsequent withdrawal with conversation unblocking."""
    session, users = dpdp_db
    cust_id = "919876543210"

    # Initially record customer opt-in
    payload = {
        "channel": "whatsapp",
        "consent_version": "dpdp-v1.0",
        "purposes": ["order_fulfillment", "customer_support"],
        "notice_text": "Customer accepted DPDP notice",
    }
    res = client.post(f"/privacy/customers/{cust_id}/consent", json=payload, headers={"X-Tenant-Id": "test-store"})
    assert res.status_code == 200
    assert res.json()["status"] == "granted"

    # Verify consent record saved in DB
    key = customer_lookup_hash(cust_id, "test-store")
    consent_record = session.query(CustomerConsentORM).filter_by(customer_id_hash=key).first()
    assert consent_record is not None
    assert consent_record.status == "granted"
    assert "order_fulfillment" in consent_record.purposes

    # Verify audit event was logged
    audit = session.query(AuditLogORM).filter_by(action="privacy:consent_grant", target_id=key).first()
    assert audit is not None

    # Check status endpoint with seller auth
    headers = _make_auth_headers(session, users["owner"])
    status_res = client.get(f"/privacy/customers/{cust_id}/consent", headers=headers)
    assert status_res.status_code == 200
    data = status_res.json()
    assert data["has_active_consent"] is True
    assert "order_fulfillment" in data["active_purposes"]

    # Customer withdraws consent
    withdraw_res = client.post(
        f"/privacy/customers/{cust_id}/consent/withdraw",
        json={"reason": "Customer opted out via STOP"},
        headers={"X-Tenant-Id": "test-store"},
    )
    assert withdraw_res.status_code == 200
    assert withdraw_res.json()["withdrawn"] is True

    # Check consent status again
    status_res2 = client.get(f"/privacy/customers/{cust_id}/consent", headers=headers)
    assert status_res2.json()["has_active_consent"] is False


# ==============================================================================
# 2. DATA EXPORT & ERASURE (DPDP RIGHT OF ACCESS & ERASURE)
# ==============================================================================

def test_dpdp_customer_data_export(dpdp_db, client):
    """Test full DPDP personal data export containing conversations, orders, and consents."""
    session, users = dpdp_db
    cust_id = "customer-dpdp-42"
    key = customer_lookup_hash(cust_id, "test-store")

    # Seed conversation, message, order, and consent
    conv = ConversationORM(tenant_id="test-store", customer_id=cust_id, channel="whatsapp")
    session.add(conv)
    session.flush()

    msg = MessageORM(
        tenant_id="test-store", conversation_id=conv.id, message_id="msg-dpdp-1",
        sender="customer", text="How much is the silk scarf?",
    )
    session.add(msg)

    order = OrderORM(
        tenant_id="test-store", order_id="ord-dpdp-1", customer_id=cust_id,
        product_id="prod-1", product_name="Silk Scarf", quantity=1, unit_price=1200.0,
        status="paid", customer_name="Priya Sharma", customer_phone="919811122233",
        customer_email="priya@example.com", shipping_address="12 MG Road",
        shipping_city="Bengaluru", shipping_state="Karnataka", postal_code="560001",
    )
    session.add(order)

    consent = CustomerConsentORM(
        tenant_id="test-store", customer_id=cust_id, customer_id_hash=key,
        channel="whatsapp", purposes=["order_fulfillment"], status="granted",
    )
    session.add(consent)
    session.commit()

    headers = _make_auth_headers(session, users["admin"])
    res = client.get(f"/privacy/customers/{cust_id}/export", headers=headers)
    assert res.status_code == 200
    export = res.json()

    assert export["customer_id"] == cust_id
    assert len(export["conversations"]) == 1
    assert export["conversations"][0]["messages"][0]["text"] == "How much is the silk scarf?"
    assert len(export["orders"]) == 1
    assert export["orders"][0]["order_id"] == "ord-dpdp-1"
    assert export["orders"][0]["customer_name"] == "Priya Sharma"
    assert len(export["consents"]) == 1
    assert export["consents"][0]["status"] == "granted"
    assert export["dpdp_metadata"]["section"] == "Section 11 (Right to Access Personal Data)"

    # Verify export audit event
    audit = session.query(AuditLogORM).filter_by(action="privacy:export", target_id=key).first()
    assert audit is not None
    assert audit.actor_role == "admin"


def test_dpdp_customer_data_erasure_and_order_anonymization(dpdp_db, client):
    """Test customer data erasure removes transcripts and anonymizes retained tax orders."""
    session, users = dpdp_db
    cust_id = "customer-erasure-99"
    key = customer_lookup_hash(cust_id, "test-store")

    conv = ConversationORM(tenant_id="test-store", customer_id=cust_id, channel="whatsapp")
    session.add(conv)
    session.flush()

    msg = MessageORM(
        tenant_id="test-store", conversation_id=conv.id, message_id="msg-era-1",
        sender="customer", text="Secret customer chat",
    )
    session.add(msg)

    order = OrderORM(
        tenant_id="test-store", order_id="ord-era-99", customer_id=cust_id,
        product_id="prod-2", product_name="Pashmina Shawl", quantity=1, unit_price=8500.0,
        status="delivered", customer_name="Rahul Verma", customer_phone="919988776655",
        customer_email="rahul@example.com", shipping_address="Flat 4B, Indiranagar",
    )
    session.add(order)

    consent = CustomerConsentORM(
        tenant_id="test-store", customer_id=cust_id, customer_id_hash=key,
        channel="whatsapp", status="granted",
    )
    session.add(consent)
    session.commit()

    headers = _make_auth_headers(session, users["owner"])
    res = client.delete(f"/privacy/customers/{cust_id}", headers=headers)
    assert res.status_code == 200
    assert res.json() == {"deleted": True, "conversations_removed": 1, "orders_anonymized": 1}

    # Verify conversation & message are completely deleted
    assert session.query(ConversationORM).filter_by(customer_id_hash=key).count() == 0
    assert session.query(MessageORM).filter_by(message_id="msg-era-1").count() == 0

    # Verify order is anonymized (PII stripped, record kept for GST statutory compliance)
    retained_order = session.query(OrderORM).filter_by(order_id="ord-era-99").one()
    assert retained_order.customer_id == "deleted:ord-era-99"
    assert retained_order.customer_name is None
    assert retained_order.customer_phone is None
    assert retained_order.customer_email is None
    assert retained_order.shipping_address is None
    assert retained_order.unit_price == 8500.0  # Accounting numbers preserved

    # Verify consent revoked/marked erased
    updated_consent = session.query(CustomerConsentORM).filter_by(customer_id_hash=key).first()
    assert updated_consent.status == "withdrawn"

    # Verify audit event
    audit = session.query(AuditLogORM).filter_by(action="privacy:delete", target_id=key).first()
    assert audit is not None


# ==============================================================================
# 3. RETENTION SETTINGS & RUNNER
# ==============================================================================

def test_retention_policy_crud_and_purge_execution(dpdp_db, client):
    """Test retrieving, updating retention periods and running automated purges."""
    session, users = dpdp_db
    headers = _make_auth_headers(session, users["owner"])

    # 1. Get default retention settings
    get_res = client.get("/privacy/retention", headers=headers)
    assert get_res.status_code == 200
    assert get_res.json()["conversation_retention_days"] == 90
    assert get_res.json()["order_pii_retention_days"] == 730

    # 2. Update retention policy
    update_payload = {
        "conversation_retention_days": 60,
        "order_pii_retention_days": 365,
        "audit_log_retention_days": 180,
        "inactive_customer_retention_days": 90,
        "auto_purge_enabled": True,
    }
    put_res = client.put("/privacy/retention", json=update_payload, headers=headers)
    assert put_res.status_code == 200
    assert put_res.json()["conversation_retention_days"] == 60

    # 3. Seed old records past retention cutoff
    old_time = utcnow() - timedelta(days=95)
    old_conv = ConversationORM(tenant_id="test-store", customer_id="old-c", channel="whatsapp", created_at=old_time)
    session.add(old_conv)

    old_order = OrderORM(
        tenant_id="test-store", order_id="ord-old-1", customer_id="old-c",
        product_id="p-old", product_name="Old Item", quantity=1, unit_price=50.0,
        customer_name="Old Customer", customer_phone="9999999999",
        created_at=utcnow() - timedelta(days=400),
    )
    session.add(old_order)
    session.commit()

    # 4. Run retention purge
    run_res = client.post("/privacy/retention/run", headers=headers)
    assert run_res.status_code == 200
    assert run_res.json()["status"] == "completed"
    assert run_res.json()["purged"]["conversations_removed"] >= 1
    assert run_res.json()["purged"]["orders_anonymized"] >= 1

    # Verify old conv removed, order anonymized
    assert session.query(ConversationORM).filter_by(id=old_conv.id).first() is None
    anonymized_order = session.query(OrderORM).filter_by(order_id="ord-old-1").one()
    assert anonymized_order.customer_name is None


# ==============================================================================
# 4. AUDIT LOGGING & COMPLIANCE TRAIL
# ==============================================================================

def test_audit_logs_query_and_filtering(dpdp_db, client):
    """Test querying audit logs with pagination and action filtering."""
    session, users = dpdp_db

    # Manually log multiple events
    log_audit_event(session, action="test:action1", target_type="test", target_id="1", actor={"role": "owner", "user_id": users["owner"].id}, commit=True)
    log_audit_event(session, action="test:action2", target_type="test", target_id="2", actor={"role": "admin", "user_id": users["admin"].id}, commit=True)

    headers = _make_auth_headers(session, users["admin"])
    res = client.get("/privacy/audit-logs", headers=headers)
    assert res.status_code == 200
    data = res.json()
    assert data["total"] >= 2

    # Filter by action
    filtered = client.get("/privacy/audit-logs?action=test:action1", headers=headers)
    assert filtered.status_code == 200
    assert all(item["action"] == "test:action1" for item in filtered.json()["logs"])


# ==============================================================================
# 5. ROLE-BASED ACCESS CONTROL (RBAC) TESTS
# ==============================================================================

def test_rbac_permission_enforcement(dpdp_db, client):
    """Verify owner, admin, staff, and viewer permission boundaries."""
    session, users = dpdp_db

    owner_headers = _make_auth_headers(session, users["owner"])
    admin_headers = _make_auth_headers(session, users["admin"])
    staff_headers = _make_auth_headers(session, users["staff"])
    viewer_headers = _make_auth_headers(session, users["viewer"])

    # 1. Privacy Delete: Owner & Admin allowed; Staff & Viewer forbidden (403)
    assert client.delete("/privacy/customers/dummy", headers=owner_headers).status_code == 200
    assert client.delete("/privacy/customers/dummy", headers=admin_headers).status_code == 200
    assert client.delete("/privacy/customers/dummy", headers=staff_headers).status_code == 403
    assert client.delete("/privacy/customers/dummy", headers=viewer_headers).status_code == 403

    # 2. Retention Settings Update: Owner allowed; Admin, Staff, Viewer forbidden
    retention_payload = {"conversation_retention_days": 90, "order_pii_retention_days": 730, "audit_log_retention_days": 365, "inactive_customer_retention_days": 180, "auto_purge_enabled": True}
    assert client.put("/privacy/retention", json=retention_payload, headers=owner_headers).status_code == 200
    assert client.put("/privacy/retention", json=retention_payload, headers=admin_headers).status_code == 403
    assert client.put("/privacy/retention", json=retention_payload, headers=staff_headers).status_code == 403
    assert client.put("/privacy/retention", json=retention_payload, headers=viewer_headers).status_code == 403

    # 3. Audit Logs Read: Owner & Admin allowed; Staff & Viewer forbidden
    assert client.get("/privacy/audit-logs", headers=owner_headers).status_code == 200
    assert client.get("/privacy/audit-logs", headers=admin_headers).status_code == 200
    assert client.get("/privacy/audit-logs", headers=staff_headers).status_code == 403
    assert client.get("/privacy/audit-logs", headers=viewer_headers).status_code == 403


def test_member_and_role_management_api(dpdp_db, client):
    """Test owner inviting members, changing roles, and removing access."""
    session, users = dpdp_db
    owner_headers = _make_auth_headers(session, users["owner"])

    # 1. List members
    list_res = client.get("/tenant/members", headers=owner_headers)
    assert list_res.status_code == 200
    assert len(list_res.json()["members"]) == 4

    # 2. Add a new staff member
    new_member_payload = {
        "email": "newsupport@test.com",
        "role": "staff",
        "password": "ValidPassword123!",
    }
    add_res = client.post("/tenant/members", json=new_member_payload, headers=owner_headers)
    assert add_res.status_code == 201
    new_user_id = add_res.json()["user_id"]

    # 3. Update role to admin
    role_res = client.put(f"/tenant/members/{new_user_id}/role", json={"role": "admin"}, headers=owner_headers)
    assert role_res.status_code == 200
    assert role_res.json()["role"] == "admin"

    # 4. Remove member
    del_res = client.delete(f"/tenant/members/{new_user_id}", headers=owner_headers)
    assert del_res.status_code == 200
    assert del_res.json()["removed"] is True


# ==============================================================================
# 6. WHATSAPP TEMPLATE MESSAGES (OUTSIDE 24-HOUR WINDOW)
# ==============================================================================

def test_whatsapp_template_outside_24h_window(dpdp_db, monkeypatch):
    """Test sending approved WhatsApp template message when 24h freeform window is closed."""
    session, users = dpdp_db

    # Create expired WhatsApp conversation (>24 hours)
    conv_time = utcnow() - timedelta(hours=30)
    conv = ConversationORM(
        tenant_id="test-store", customer_id="919999900000", channel="whatsapp",
        created_at=conv_time, last_customer_message_at=conv_time,
    )
    session.add(conv)
    session.commit()

    # Track template calls
    sent_templates = []
    monkeypatch.setattr(
        "core.meta.meta_cloud.send_whatsapp_template",
        lambda recipient_id, body_text="", **kwargs: sent_templates.append((recipient_id, body_text, kwargs)) or {"messages": [{"id": "wamid.tmpl_999"}]},
    )

    # 1. Freeform reply without template is rejected with 422
    with pytest.raises(Exception) as exc:
        send_seller_reply(
            conv.id,
            SellerReplyPayload(text="Freeform reply"),
            _seller={"tenant_id": "test-store", "role": "owner"},
            db=session,
        )
    assert "24-hour" in str(exc.value)

    # 2. Approved template message succeeds outside 24h window
    reply = send_seller_reply(
        conv.id,
        SellerReplyPayload(
            text="Your order #1024 has shipped!",
            template_name="shipping_update",
            is_template=True,
            template_params=["1024", "Shipped"],
        ),
        _seller={"tenant_id": "test-store", "role": "owner"},
        db=session,
    )
    assert reply["status"] == "sent"
    assert reply["is_template"] is True
    assert len(sent_templates) == 1
    assert sent_templates[0][0] == "919999900000"
    assert sent_templates[0][2]["template_name"] == "shipping_update"

    # Verify message recorded in DB with intent 'template_message'
    saved_msg = session.query(MessageORM).filter_by(message_id=reply["message_id"]).one()
    assert saved_msg.intent == "template_message"
    assert saved_msg.provider_message_id == "wamid.tmpl_999"


def test_dedicated_template_message_endpoint(dpdp_db, client, monkeypatch):
    """Test dedicated POST /conversations/{id}/template-message endpoint."""
    session, users = dpdp_db
    conv = ConversationORM(tenant_id="test-store", customer_id="919888877777", channel="whatsapp")
    session.add(conv)
    session.commit()

    templates_sent = []
    monkeypatch.setattr(
        "core.meta.meta_cloud.send_whatsapp_template",
        lambda *args, **kwargs: templates_sent.append((args, kwargs)) or {"messages": [{"id": "wamid.post_123"}]},
    )

    headers = _make_auth_headers(session, users["staff"])
    payload = {
        "template_name": "order_confirmation",
        "language_code": "en",
        "body_text": "Order #4004 is confirmed.",
        "parameters": ["4004", "Confirmed"],
    }
    res = client.post(f"/conversations/{conv.id}/template-message", json=payload, headers=headers)
    assert res.status_code == 200
    assert res.json()["status"] == "sent"
    assert res.json()["template_name"] == "order_confirmation"
    assert len(templates_sent) == 1
