"""Subscription, billing plans, and monthly resource tracking models."""
from datetime import datetime
from typing import TYPE_CHECKING, Optional
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, PrimaryKeyConstraint, String, Text, false, text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from core.time import utcnow
from db.base import Base

import db.tenant_models  # noqa: F401
if TYPE_CHECKING:
    from db.tenant_models import TenantORM


class TenantSubscriptionORM(Base):
    """Stores the active SaaS subscription tier, Razorpay link, and lifecycle status for a tenant."""
    __tablename__ = "tenant_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tenants.id", ondelete="CASCADE"), unique=True, index=True, nullable=False
    )
    plan_id: Mapped[str] = mapped_column(String(64), nullable=False, default="starter", server_default=text("'starter'"))
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="trialing", server_default=text("'trialing'")
    )  # trialing, active, past_due, halted, cancelled, expired
    razorpay_subscription_id: Mapped[Optional[str]] = mapped_column(String(128), unique=True, index=True, nullable=True)
    razorpay_plan_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    trial_starts_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    trial_ends_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    current_period_start: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    current_period_end: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    halted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_payment_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )

    # Relationship to Tenant
    tenant: Mapped["TenantORM"] = relationship("TenantORM", back_populates="subscription")


class TenantMonthlyUsageORM(Base):
    """Tracks monthly conversation volume and LLM spend per tenant for quota enforcement."""
    __tablename__ = "tenant_monthly_usage"
    __table_args__ = (PrimaryKeyConstraint("tenant_id", "billing_cycle", name="pk_tenant_monthly_usage"),)

    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    billing_cycle: Mapped[str] = mapped_column(String(7), nullable=False)  # e.g. "2026-10"
    conversation_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    llm_call_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )
