"""Tenant-scoped customer data export, erasure, consent, retention, and DPDP audit controls."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import desc
from sqlalchemy.orm import Session

from core.audit import log_audit_event
from core.config import settings
from core.security import (
    require_admin_access,
    require_owner_access,
    require_permission,
    require_seller_access,
)
from core.time import utcnow
from db.base import get_db
from db.conversation_models import (
    ConversationNoteORM,
    ConversationORM,
    CustomerConsentORM,
    MessageORM,
    OrderORM,
)
from db.pii import customer_lookup_hash
from db.security_models import AuditLogORM, TenantRetentionPolicyORM
from db.tenant_models import TenantORM
from db.tenant_scope import current_tenant_id

router = APIRouter(prefix="/privacy", tags=["privacy"])


# ==============================================================================
# SCHEMAS
# ==============================================================================

class CustomerConsentPayload(BaseModel):
    channel: str = Field(default="whatsapp", pattern=r"^(whatsapp|instagram|website|telegram)$")
    consent_version: str = Field(default="dpdp-v1.0", max_length=32)
    purposes: list[str] = Field(
        default_factory=lambda: [
            "order_fulfillment",
            "customer_support",
            "transactional_notifications",
        ]
    )
    notice_text: Optional[str] = None


class ConsentWithdrawPayload(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=255)


class RetentionPolicyPayload(BaseModel):
    conversation_retention_days: int = Field(default=90, ge=7, le=1825)
    order_pii_retention_days: int = Field(default=730, ge=30, le=3650)
    audit_log_retention_days: int = Field(default=365, ge=30, le=3650)
    inactive_customer_retention_days: int = Field(default=180, ge=30, le=1825)
    auto_purge_enabled: bool = Field(default=True)


# ==============================================================================
# DPDP NOTICE GENERATOR
# ==============================================================================

def generate_dpdp_consent_notice(tenant_name: str = "SellerPilot Merchant") -> dict[str, Any]:
    """Generate statutory DPDP Act 2023 itemised notice in English and Hindi."""
    return {
        "statutory_basis": "Digital Personal Data Protection Act, 2023 (Section 5 & Section 6 Notice)",
        "notice_version": "dpdp-2023-v1.0",
        "data_fiduciary": {
            "name": tenant_name,
            "business_type": "Direct-to-Consumer (D2C) Retail Commerce",
            "grievance_officer": {
                "name": "Data Protection & Grievance Redressal Officer",
                "email": "privacy-grievance@sellerpilot.ai",
                "address": "SellerPilot AI Compliance Operations, Bengaluru, Karnataka, India",
                "redressal_turnaround_days": 30,
            },
        },
        "personal_data_categories": [
            {
                "category": "Identity & Contact Identifiers",
                "fields": ["Customer Name", "Phone / WhatsApp Number", "Instagram Handle", "Hashed Customer Key"],
                "purpose": "Customer identification, account lookup, order attribution, and authenticated communication.",
            },
            {
                "category": "Shipping & Fulfilment Details",
                "fields": ["Street Address", "City", "State", "Postal / PIN Code", "Recipient Phone Number", "Email"],
                "purpose": "Order packaging, courier handover (Shiprocket), doorstep delivery, and delivery status notifications.",
            },
            {
                "category": "Conversational & Support Transcripts",
                "fields": ["Message text", "Product queries", "Timestamps", "Channel identifiers", "Agent actions"],
                "purpose": "Conversational assistance, order status tracking, sizing advice, and customer support escalation.",
            },
            {
                "category": "Transaction & Tax Invoicing Records",
                "fields": ["Order ID", "Product name / SKU", "Quantity", "Unit price", "Razorpay Payment ID / Link"],
                "purpose": "Payment verification, statutory GST invoice generation, refunds, and financial audit compliance.",
            },
        ],
        "data_principal_rights": {
            "right_of_access": "Right to obtain a summary of personal data processed and identities of processing entities.",
            "right_to_correction": "Right to correction, completion, and updating of inaccurate personal data.",
            "right_to_erasure": "Right to erasure of personal data that is no longer necessary for the specified purpose, subject to tax/legal retention obligations.",
            "right_to_grievance_redressal": "Right to lodge a complaint with our Grievance Officer and escalate to the Data Protection Board of India.",
            "right_to_nominate": "Right to nominate an individual to exercise rights in the event of death or incapacity.",
        },
        "withdrawal_mechanism": {
            "description": "You may withdraw consent at any time without penalty by sending 'STOP' or 'OPT OUT' in chat or contacting privacy-grievance@sellerpilot.ai.",
            "effect": "Withdrawal ceases future processing but does not affect the legality of processing completed prior to withdrawal.",
        },
        "multilingual_summaries": {
            "en": (
                f"{tenant_name} collects your name, phone number, delivery address, and chat messages "
                "solely to fulfill your purchases, generate tax invoices, and assist you with support questions. "
                "You may access, correct, or delete your personal data or withdraw consent at any time."
            ),
            "hi": (
                f"{tenant_name} आपके नाम, फ़ोन नंबर, डिलीवरी पते और बातचीत का उपयोग केवल आपके ऑर्डर को पूरा करने, "
                "जीएसटी इनवॉइस बनाने और सहायता प्रदान करने के लिए करता है। आप किसी भी समय अपने डेटा को देख सकते हैं, "
                "सुधार सकते हैं, हटाने का अनुरोध कर सकते हैं या सहमति वापस ले सकते हैं।"
            ),
        },
    }


# ==============================================================================
# CORE PRIVACY OPERATIONS
# ==============================================================================

def export_customer_data(
    db: Session,
    customer_id: str,
    actor: dict | None = None,
    request: Request | None = None,
) -> dict:
    tenant_id = current_tenant_id.get() or "default"
    key = customer_lookup_hash(customer_id, tenant_id)
    
    # 1. Conversations & Messages
    conversations = db.query(ConversationORM).filter_by(customer_id_hash=key).all()
    conversation_data = []
    for conversation in conversations:
        messages = (
            db.query(MessageORM)
            .filter_by(conversation_id=conversation.id)
            .order_by(MessageORM.timestamp)
            .all()
        )
        conversation_data.append({
            "channel": conversation.channel,
            "created_at": conversation.created_at.isoformat(),
            "messages": [
                {
                    "sender": row.sender,
                    "text": row.text,
                    "timestamp": row.timestamp.isoformat(),
                    "delivery_status": row.delivery_status,
                }
                for row in messages
            ],
        })

    # 2. Orders
    orders = db.query(OrderORM).filter_by(customer_id_hash=key).all()
    order_data = [
        {
            "order_id": order.order_id,
            "status": order.status,
            "product_name": order.product_name,
            "quantity": order.quantity,
            "unit_price": order.unit_price,
            "customer_name": order.customer_name,
            "customer_phone": order.customer_phone,
            "customer_email": order.customer_email,
            "shipping_address": order.shipping_address,
            "shipping_city": order.shipping_city,
            "shipping_state": order.shipping_state,
            "postal_code": order.postal_code,
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": order.razorpay_payment_id,
            "shipment_id": order.shipment_id,
            "awb_code": order.awb_code,
            "created_at": order.created_at.isoformat(),
        }
        for order in orders
    ]

    # 3. DPDP Consents
    consents = db.query(CustomerConsentORM).filter_by(customer_id_hash=key).all()
    consent_data = [
        {
            "channel": c.channel,
            "consent_version": c.consent_version,
            "purposes": c.purposes,
            "status": c.status,
            "granted_at": c.granted_at.isoformat() if c.granted_at else None,
            "withdrawn_at": c.withdrawn_at.isoformat() if c.withdrawn_at else None,
        }
        for c in consents
    ]

    # Log audit event for data principal access
    log_audit_event(
        db,
        action="privacy:export",
        target_type="customer",
        target_id=key,
        details={"conversations_count": len(conversations), "orders_count": len(orders)},
        actor=actor,
        request=request,
        commit=True,
    )

    return {
        "tenant_id": tenant_id,
        "customer_id": customer_id,
        "conversations": conversation_data,
        "orders": order_data,
        "consents": consent_data,
        "dpdp_metadata": {
            "statutory_act": "Digital Personal Data Protection Act, 2023",
            "section": "Section 11 (Right to Access Personal Data)",
        },
        "exported_at": utcnow().isoformat(),
    }


def erase_customer_data(
    db: Session,
    customer_id: str,
    actor: dict | None = None,
    request: Request | None = None,
) -> dict:
    tenant_id = current_tenant_id.get() or "default"
    key = customer_lookup_hash(customer_id, tenant_id)

    # 1. Remove conversations (cascades to messages and notes)
    conversations = db.query(ConversationORM).filter_by(customer_id_hash=key).all()
    for conversation in conversations:
        db.delete(conversation)

    # 2. Anonymize retained order records (Section 8(1)(a) tax and accounting retention)
    orders = db.query(OrderORM).filter_by(customer_id_hash=key).all()
    for order in orders:
        order.customer_id = f"deleted:{order.order_id}"
        order.customer_id_hash = customer_lookup_hash(order.customer_id, tenant_id)
        order.customer_name = order.customer_phone = order.customer_email = None
        order.shipping_address = order.shipping_city = order.shipping_state = order.postal_code = None

    # 3. Withdraw and redact consent records
    consents = db.query(CustomerConsentORM).filter_by(customer_id_hash=key).all()
    for consent in consents:
        consent.status = "withdrawn"
        consent.withdrawn_at = utcnow()
        consent.notice_text = "Erased per customer deletion request."

    db.commit()

    # Log audit event for customer erasure
    log_audit_event(
        db,
        action="privacy:delete",
        target_type="customer",
        target_id=key,
        details={
            "conversations_removed": len(conversations),
            "orders_anonymized": len(orders),
            "consents_revoked": len(consents),
        },
        actor=actor,
        request=request,
        commit=True,
    )

    return {
        "deleted": True,
        "conversations_removed": len(conversations),
        "orders_anonymized": len(orders),
    }


def anonymize_expired_customer_data(db: Session, retention_days: int) -> dict[str, int]:
    """Purge old conversations and strip customer identifiers from retained orders."""
    cutoff = utcnow() - timedelta(days=retention_days)
    tenant_id = current_tenant_id.get() or "default"
    
    old_conversations = db.query(ConversationORM).filter(ConversationORM.created_at < cutoff).all()
    for conversation in old_conversations:
        db.delete(conversation)

    orders = db.query(OrderORM).filter(
        OrderORM.created_at < cutoff,
        OrderORM.customer_name.is_not(None)
        | OrderORM.customer_phone.is_not(None)
        | OrderORM.shipping_address.is_not(None)
        | OrderORM.customer_email.is_not(None),
    ).all()
    for order in orders:
        order.customer_id = f"deleted:{order.order_id}"
        order.customer_id_hash = customer_lookup_hash(order.customer_id, tenant_id)
        order.customer_name = order.customer_phone = order.customer_email = None
        order.shipping_address = order.shipping_city = order.shipping_state = order.postal_code = None
    db.commit()
    return {"conversations_removed": len(old_conversations), "orders_anonymized": len(orders)}


def run_tenant_retention_purge(db: Session, tenant_id: str) -> dict[str, int]:
    """Execute retention purge based on tenant's configured policy."""
    policy = db.query(TenantRetentionPolicyORM).filter_by(tenant_id=tenant_id).first()
    conv_days = policy.conversation_retention_days if policy else 90
    order_days = policy.order_pii_retention_days if policy else 730
    audit_days = policy.audit_log_retention_days if policy else 365

    # 1. Purge old conversations
    conv_cutoff = utcnow() - timedelta(days=conv_days)
    old_convs = db.query(ConversationORM).filter(
        ConversationORM.tenant_id == tenant_id,
        ConversationORM.created_at < conv_cutoff,
    ).all()
    for c in old_convs:
        db.delete(c)

    # 2. Anonymize old orders
    order_cutoff = utcnow() - timedelta(days=order_days)
    old_orders = db.query(OrderORM).filter(
        OrderORM.tenant_id == tenant_id,
        OrderORM.created_at < order_cutoff,
        OrderORM.customer_name.is_not(None) | OrderORM.customer_phone.is_not(None),
    ).all()
    for o in old_orders:
        o.customer_id = f"deleted:{o.order_id}"
        o.customer_id_hash = customer_lookup_hash(o.customer_id, tenant_id)
        o.customer_name = o.customer_phone = o.customer_email = None
        o.shipping_address = o.shipping_city = o.shipping_state = o.postal_code = None

    # 3. Purge expired audit logs
    audit_cutoff = utcnow() - timedelta(days=audit_days)
    expired_audits = db.query(AuditLogORM).filter(
        AuditLogORM.tenant_id == tenant_id,
        AuditLogORM.created_at < audit_cutoff,
    ).all()
    for a in expired_audits:
        db.delete(a)

    if policy:
        policy.last_run_at = utcnow()

    db.commit()
    return {
        "conversations_removed": len(old_convs),
        "orders_anonymized": len(old_orders),
        "audit_logs_purged": len(expired_audits),
    }


# ==============================================================================
# API ENDPOINTS
# ==============================================================================

@router.get("/consent-notice")
def get_consent_notice(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Retrieve DPDP Act 2023 compliant consent notice for customers."""
    tenant_id = current_tenant_id.get() or "default"
    tenant = db.query(TenantORM).filter_by(id=tenant_id).first()
    store_name = tenant.name if tenant else "SellerPilot Store"
    return generate_dpdp_consent_notice(store_name)


@router.post("/customers/{customer_id}/consent")
def record_customer_consent(
    customer_id: str,
    payload: CustomerConsentPayload,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Record customer opt-in and consent notice acknowledgment under DPDP."""
    tenant_id = current_tenant_id.get() or "default"
    key = customer_lookup_hash(customer_id, tenant_id)

    client_ip = None
    if getattr(request, "client", None):
        client_ip = request.client.host
    user_agent = request.headers.get("user-agent")

    consent = CustomerConsentORM(
        tenant_id=tenant_id,
        customer_id=customer_id,
        customer_id_hash=key,
        channel=payload.channel,
        consent_version=payload.consent_version,
        purposes=payload.purposes,
        status="granted",
        ip_address=client_ip,
        user_agent=user_agent[:255] if user_agent else None,
        notice_text=payload.notice_text or "DPDP Section 5/6 Itemised Notice Accepted",
        granted_at=utcnow(),
    )
    db.add(consent)

    # Unset conversation opt-out if active
    conversations = db.query(ConversationORM).filter_by(customer_id_hash=key).all()
    for conv in conversations:
        conv.opted_out = False

    db.commit()

    log_audit_event(
        db,
        action="privacy:consent_grant",
        target_type="customer_consent",
        target_id=key,
        details={"channel": payload.channel, "purposes": payload.purposes},
        request=request,
        commit=True,
    )
    return {
        "status": "granted",
        "customer_id": customer_id,
        "channel": payload.channel,
        "consent_version": payload.consent_version,
        "granted_at": consent.granted_at.isoformat(),
    }


@router.post("/customers/{customer_id}/consent/withdraw")
def withdraw_customer_consent(
    customer_id: str,
    payload: ConsentWithdrawPayload,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Record customer opt-out / consent withdrawal per DPDP Act 2023 Section 6(4)."""
    tenant_id = current_tenant_id.get() or "default"
    key = customer_lookup_hash(customer_id, tenant_id)

    consents = db.query(CustomerConsentORM).filter_by(customer_id_hash=key, status="granted").all()
    for consent in consents:
        consent.status = "withdrawn"
        consent.withdrawn_at = utcnow()

    # Mark customer conversations as opted out
    conversations = db.query(ConversationORM).filter_by(customer_id_hash=key).all()
    for conv in conversations:
        conv.opted_out = True

    db.commit()

    log_audit_event(
        db,
        action="privacy:consent_withdraw",
        target_type="customer_consent",
        target_id=key,
        details={"reason": payload.reason, "consents_withdrawn": len(consents)},
        request=request,
        commit=True,
    )
    return {
        "withdrawn": True,
        "customer_id": customer_id,
        "consents_updated": len(consents),
        "withdrawn_at": utcnow().isoformat(),
    }


@router.get("/customers/{customer_id}/consent")
def get_customer_consent_status(
    customer_id: str,
    seller: dict = Depends(require_seller_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Check customer consent status and audit history."""
    tenant_id = current_tenant_id.get() or "default"
    key = customer_lookup_hash(customer_id, tenant_id)
    consents = db.query(CustomerConsentORM).filter_by(customer_id_hash=key).all()
    active_consents = [c for c in consents if c.status == "granted"]

    return {
        "customer_id": customer_id,
        "has_active_consent": len(active_consents) > 0,
        "active_purposes": sorted(list({p for c in active_consents for p in (c.purposes or [])})),
        "consent_history": [
            {
                "id": c.id,
                "channel": c.channel,
                "version": c.consent_version,
                "status": c.status,
                "purposes": c.purposes,
                "granted_at": c.granted_at.isoformat() if c.granted_at else None,
                "withdrawn_at": c.withdrawn_at.isoformat() if c.withdrawn_at else None,
            }
            for c in consents
        ],
    }


@router.get("/customers/{customer_id}/export")
def customer_data_export(
    customer_id: str,
    request: Request,
    seller: dict = Depends(require_permission("privacy:export")),
    db: Session = Depends(get_db),
) -> dict:
    """Download full DPDP Section 11 personal data export for a customer."""
    return export_customer_data(db, customer_id, actor=seller, request=request)


@router.delete("/customers/{customer_id}")
def delete_customer_data(
    customer_id: str,
    request: Request,
    seller: dict = Depends(require_permission("privacy:delete")),
    db: Session = Depends(get_db),
) -> dict:
    """Execute DPDP Section 12 right to erasure for a customer."""
    return erase_customer_data(db, customer_id, actor=seller, request=request)


@router.get("/retention")
def get_retention_policy(
    seller: dict = Depends(require_permission("privacy:retention_read")),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """View tenant data retention configuration."""
    tenant_id = current_tenant_id.get() or "default"
    policy = db.query(TenantRetentionPolicyORM).filter_by(tenant_id=tenant_id).first()
    if not policy:
        policy = TenantRetentionPolicyORM(tenant_id=tenant_id)
        db.add(policy)
        db.commit()

    return {
        "tenant_id": tenant_id,
        "conversation_retention_days": policy.conversation_retention_days,
        "order_pii_retention_days": policy.order_pii_retention_days,
        "audit_log_retention_days": policy.audit_log_retention_days,
        "inactive_customer_retention_days": policy.inactive_customer_retention_days,
        "auto_purge_enabled": policy.auto_purge_enabled,
        "last_run_at": policy.last_run_at.isoformat() if policy.last_run_at else None,
        "updated_at": policy.updated_at.isoformat() if policy.updated_at else None,
    }


@router.put("/retention")
def update_retention_policy(
    payload: RetentionPolicyPayload,
    request: Request,
    seller: dict = Depends(require_permission("privacy:retention_manage")),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Configure tenant data retention policy (owner only)."""
    tenant_id = current_tenant_id.get() or "default"
    policy = db.query(TenantRetentionPolicyORM).filter_by(tenant_id=tenant_id).first()
    if not policy:
        policy = TenantRetentionPolicyORM(tenant_id=tenant_id)
        db.add(policy)

    policy.conversation_retention_days = payload.conversation_retention_days
    policy.order_pii_retention_days = payload.order_pii_retention_days
    policy.audit_log_retention_days = payload.audit_log_retention_days
    policy.inactive_customer_retention_days = payload.inactive_customer_retention_days
    policy.auto_purge_enabled = payload.auto_purge_enabled
    policy.updated_at = utcnow()
    db.commit()

    log_audit_event(
        db,
        action="retention:update",
        target_type="retention_policy",
        target_id=tenant_id,
        details=payload.model_dump(),
        actor=seller,
        request=request,
        commit=True,
    )

    return {
        "tenant_id": tenant_id,
        "conversation_retention_days": policy.conversation_retention_days,
        "order_pii_retention_days": policy.order_pii_retention_days,
        "audit_log_retention_days": policy.audit_log_retention_days,
        "inactive_customer_retention_days": policy.inactive_customer_retention_days,
        "auto_purge_enabled": policy.auto_purge_enabled,
        "updated_at": policy.updated_at.isoformat(),
    }


@router.post("/retention/run")
def execute_retention_run(
    request: Request,
    seller: dict = Depends(require_permission("privacy:retention_manage")),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Run on-demand data retention purge across conversations, orders, and audits."""
    tenant_id = current_tenant_id.get() or "default"
    counts = run_tenant_retention_purge(db, tenant_id)

    log_audit_event(
        db,
        action="retention:run",
        target_type="retention_purge",
        target_id=tenant_id,
        details=counts,
        actor=seller,
        request=request,
        commit=True,
    )
    return {"tenant_id": tenant_id, "status": "completed", "purged": counts}


@router.get("/audit-logs")
def list_audit_logs(
    action: Optional[str] = Query(default=None),
    actor_id: Optional[str] = Query(default=None),
    target_type: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    seller: dict = Depends(require_permission("audit:read")),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Retrieve compliance audit trail logs with filtering and pagination."""
    tenant_id = current_tenant_id.get() or "default"
    query = db.query(AuditLogORM).filter(AuditLogORM.tenant_id == tenant_id)

    if action:
        query = query.filter(AuditLogORM.action == action)
    if actor_id:
        query = query.filter(AuditLogORM.actor_id == actor_id)
    if target_type:
        query = query.filter(AuditLogORM.target_type == target_type)

    total = query.count()
    records = query.order_by(desc(AuditLogORM.created_at)).offset(offset).limit(limit).all()

    return {
        "tenant_id": tenant_id,
        "total": total,
        "limit": limit,
        "offset": offset,
        "logs": [
            {
                "id": r.id,
                "actor_id": r.actor_id,
                "actor_role": r.actor_role,
                "action": r.action,
                "target_type": r.target_type,
                "target_id": r.target_id,
                "details": r.details,
                "ip_address": r.ip_address,
                "user_agent": r.user_agent,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in records
        ],
    }
