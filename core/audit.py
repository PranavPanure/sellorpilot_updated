"""Audit trail service for DPDP Act 2023 compliance and enterprise security.

Records immutable audit events for all administrative and privacy-related actions:
- Customer data exports and deletions (DPDP right of access / right to erasure)
- Customer consent opt-in and withdrawal records
- Retention policy modifications and manual purge runs
- Role-based access modifications and user membership changes
- Tenant configuration updates
- WhatsApp template messages sent outside the customer service window
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from core.logging_redactor import redact_pii
from core.time import utcnow
from db.security_models import AuditLogORM
from db.tenant_scope import current_tenant_id

logger = logging.getLogger(__name__)


def log_audit_event(
    db: Session,
    *,
    action: str,
    target_type: str,
    target_id: str | None = None,
    details: dict[str, Any] | None = None,
    actor: dict[str, Any] | None = None,
    request: Request | None = None,
    commit: bool = False,
) -> AuditLogORM:
    """Record an immutable audit event with sanitized details and actor attribution."""
    tenant_id = (actor.get("tenant_id") if actor else None) or current_tenant_id.get() or "default"
    
    actor_id = "system"
    actor_role = "system"
    if actor:
        user_id = actor.get("user_id")
        actor_id = str(user_id) if user_id is not None else str(actor.get("auth_type") or "api_key")
        actor_role = str(actor.get("role") or "owner")

    ip_address = None
    user_agent = None
    if request:
        client = getattr(request, "client", None)
        if client and hasattr(client, "host"):
            ip_address = client.host
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            ip_address = forwarded.split(",")[0].strip()
        user_agent = request.headers.get("user-agent")
        if user_agent and len(user_agent) > 255:
            user_agent = user_agent[:255]

    safe_details = redact_pii(details or {}) if isinstance(details, dict) else {}

    audit_entry = AuditLogORM(
        tenant_id=tenant_id,
        actor_id=actor_id,
        actor_role=actor_role,
        action=action,
        target_type=target_type,
        target_id=str(target_id) if target_id is not None else None,
        details=safe_details,
        ip_address=ip_address,
        user_agent=user_agent,
        created_at=utcnow(),
    )
    db.add(audit_entry)
    if commit:
        try:
            db.commit()
        except Exception as exc:
            logger.error("Failed to commit audit event %s: %s", action, exc)
            db.rollback()
    return audit_entry
