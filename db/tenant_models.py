"""Tenant identities, encrypted merchant configuration, and user memberships."""

from datetime import datetime
from typing import TYPE_CHECKING, Optional
from sqlalchemy import DateTime, ForeignKey, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship
from core.time import utcnow
from db.base import Base

import db.billing_models  # noqa: F401

if TYPE_CHECKING:
    from db.billing_models import TenantSubscriptionORM


class TenantORM(Base):
    __tablename__ = "tenants"
    __table_args__ = (
        UniqueConstraint("shopify_shop_domain", name="uq_tenants_shopify_shop_domain"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    slug: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    api_key_hash: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    encrypted_settings: Mapped[str] = mapped_column(Text, default="", nullable=False)
    meta_phone_number_id: Mapped[str | None] = mapped_column(
        String(128), unique=True, nullable=True
    )
    meta_page_id: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    shopify_shop_domain: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, server_default=func.now(), nullable=False
    )
    memberships: Mapped[list["MembershipORM"]] = relationship(
        back_populates="tenant", cascade="all, delete-orphan"
    )
    subscription: Mapped[Optional["TenantSubscriptionORM"]] = relationship(
        "TenantSubscriptionORM",
        back_populates="tenant",
        uselist=False,
        cascade="all, delete-orphan",
    )


class UserORM(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    memberships: Mapped[list["MembershipORM"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class MembershipORM(Base):
    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("tenant_id", "user_id", name="uq_membership_tenant_user"),)
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    role: Mapped[str] = mapped_column(String(32), default="member", nullable=False)
    tenant: Mapped[TenantORM] = relationship(back_populates="memberships")
    user: Mapped[UserORM] = relationship(back_populates="memberships")


class AuthSessionORM(Base):
    """Hashed opaque browser session; the raw token exists only in the cookie."""

    __tablename__ = "auth_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    csrf_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    tenant_id: Mapped[str] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
