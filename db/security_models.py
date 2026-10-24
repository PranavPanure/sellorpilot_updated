"""Persistence for per-tenant LLM budgets and payment webhook idempotency."""

from datetime import date, datetime
from typing import Optional

from sqlalchemy import Boolean, Date, DateTime, Index, Integer, JSON, PrimaryKeyConstraint, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from core.time import utcnow
from db.base import Base
from db.tenant_scope import TenantScopedMixin


class LLMDailyUsageORM(Base):
    __tablename__ = "llm_daily_usage"

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    usage_date: Mapped[date] = mapped_column(Date, primary_key=True)
    call_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class RazorpayEventORM(TenantScopedMixin, Base):
    __tablename__ = "razorpay_events"
    __table_args__ = (PrimaryKeyConstraint("tenant_id", "event_id", name="pk_razorpay_events_tenant_event"),)

    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    processed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class AuditLogORM(TenantScopedMixin, Base):
    """Immutable audit trail of seller, admin, and system actions for DPDP and enterprise compliance."""
    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_tenant_created", "tenant_id", "created_at"),
        Index("ix_audit_logs_tenant_action", "tenant_id", "action"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor_id: Mapped[str] = mapped_column(String(128), nullable=False)
    actor_role: Mapped[str] = mapped_column(String(32), default="owner", nullable=False)
    action: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    target_type: Mapped[str] = mapped_column(String(64), nullable=False)
    target_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict, server_default=text("'{}'"), nullable=False)
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class TenantRetentionPolicyORM(TenantScopedMixin, Base):
    """Tenant-specific data retention settings aligned with DPDP and statutory tax compliance."""
    __tablename__ = "tenant_retention_policies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_retention_days: Mapped[int] = mapped_column(Integer, default=90, nullable=False)
    order_pii_retention_days: Mapped[int] = mapped_column(Integer, default=730, nullable=False)
    audit_log_retention_days: Mapped[int] = mapped_column(Integer, default=365, nullable=False)
    inactive_customer_retention_days: Mapped[int] = mapped_column(Integer, default=180, nullable=False)
    auto_purge_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

