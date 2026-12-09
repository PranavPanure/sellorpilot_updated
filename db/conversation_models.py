"""SQLAlchemy Conversation and Message ORM models.

Architectural Viva Notes:
1. Conversation State Persistence: Stores customer interactions across Instagram
   and WhatsApp to maintain multi-turn context and customer chat histories.
2. Webhook Idempotency: Uses unique indexing on message_id to prevent duplicate
   agent triggers when webhooks are retried by platforms.
3. Audit Trails: Records intent, confidence, escalation flags, and reasons directly
   alongside agent messages for analytics and supervisor review.
"""

from datetime import datetime
from core.time import utcnow
from typing import Optional
from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, JSON, String, Text, Index, false, text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from db.base import Base
from db.tenant_scope import TenantScopedMixin
from db.pii import EncryptedPII


class ConversationORM(TenantScopedMixin, Base):
    """Represents a thread of conversation with a customer on a given channel."""
    __tablename__ = "conversations"
    __table_args__ = (Index("ix_conversations_tenant_customer_channel", "tenant_id", "customer_id_hash", "channel"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    customer_id: Mapped[str] = mapped_column(EncryptedPII(), nullable=False)
    customer_id_hash: Mapped[str] = mapped_column(String(64), index=True, nullable=False, default="")
    channel: Mapped[str] = mapped_column(String(32), nullable=False)  # "instagram" or "whatsapp"
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )
    last_customer_message_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    opted_out: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    assigned_to: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    bot_paused: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    bot_paused_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    bot_paused_by: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    escalated_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    escalation_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    state: Mapped[dict] = mapped_column(JSON, default=dict, server_default=text("'{}'"), nullable=False)

    # Relationships
    messages: Mapped[list["MessageORM"]] = relationship(
        "MessageORM", back_populates="conversation", cascade="all, delete-orphan", order_by="MessageORM.timestamp"
    )
    notes: Mapped[list["ConversationNoteORM"]] = relationship(
        "ConversationNoteORM", back_populates="conversation", cascade="all, delete-orphan", order_by="ConversationNoteORM.created_at"
    )


class ConversationNoteORM(TenantScopedMixin, Base):
    """Internal notes attached to a conversation by sellers/team members."""
    __tablename__ = "conversation_notes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    author: Mapped[str] = mapped_column(String(128), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    # Relationships
    conversation: Mapped["ConversationORM"] = relationship("ConversationORM", back_populates="notes")


class CannedReplyORM(TenantScopedMixin, Base):
    """Predefined seller reply snippets for quick customer responses."""
    __tablename__ = "canned_replies"
    __table_args__ = (Index("ix_canned_replies_tenant_shortcut", "tenant_id", "shortcut", unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    shortcut: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class MessageORM(TenantScopedMixin, Base):
    """Represents an individual message exchanged within a conversation."""
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    message_id: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    sender: Mapped[str] = mapped_column(String(32), nullable=False)  # customer, agent, or seller
    text: Mapped[str] = mapped_column(EncryptedPII(), nullable=False)
    intent: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    product_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    escalated: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    escalation_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    confidence: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    delivery_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    delivery_error: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    provider_message_id: Mapped[Optional[str]] = mapped_column(String(128), unique=True, nullable=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    # Relationships
    conversation: Mapped["ConversationORM"] = relationship("ConversationORM", back_populates="messages")


class OrderORM(TenantScopedMixin, Base):
    """A paid/confirmed checkout request created only after an explicit customer action."""
    __tablename__ = "orders"
    __table_args__ = (
        Index("ix_orders_tenant_status_created", "tenant_id", "status", "created_at"),
        Index("ix_orders_tenant_idempotency", "tenant_id", "idempotency_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[str] = mapped_column(String(48), unique=True, index=True, nullable=False)
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    customer_id: Mapped[str] = mapped_column(EncryptedPII(), index=True, nullable=False)
    customer_id_hash: Mapped[str] = mapped_column(String(64), index=True, nullable=False, default="")
    customer_name: Mapped[Optional[str]] = mapped_column(EncryptedPII(), nullable=True)
    customer_phone: Mapped[Optional[str]] = mapped_column(EncryptedPII(), nullable=True)
    shipping_address: Mapped[Optional[str]] = mapped_column(EncryptedPII(), nullable=True)
    shipping_city: Mapped[Optional[str]] = mapped_column(EncryptedPII(), nullable=True)
    shipping_state: Mapped[Optional[str]] = mapped_column(EncryptedPII(), nullable=True)
    customer_email: Mapped[Optional[str]] = mapped_column(EncryptedPII(), nullable=True)
    postal_code: Mapped[Optional[str]] = mapped_column(EncryptedPII(), nullable=True)
    product_id: Mapped[str] = mapped_column(String(64), nullable=False)
    product_name: Mapped[str] = mapped_column(String(255), nullable=False)
    variant_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    external_order_id: Mapped[Optional[str]] = mapped_column(String(128), index=True, nullable=True)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_price: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="confirmed", nullable=False)
    razorpay_order_id: Mapped[Optional[str]] = mapped_column(String(64), unique=True, nullable=True)
    razorpay_payment_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    razorpay_payment_link_id: Mapped[Optional[str]] = mapped_column(String(64), unique=True, nullable=True)
    payment_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    shipment_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    awb_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    courier_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    label_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    tracking_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    stock_restored: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class CustomerConsentORM(TenantScopedMixin, Base):
    """DPDP Act 2023 consent record tracking customer opt-in, notices, and withdrawals."""
    __tablename__ = "customer_consents"
    __table_args__ = (
        Index("ix_customer_consents_lookup", "tenant_id", "customer_id_hash", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    customer_id: Mapped[str] = mapped_column(EncryptedPII(), nullable=False)
    customer_id_hash: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)  # whatsapp, instagram, website, telegram
    consent_version: Mapped[str] = mapped_column(String(32), default="dpdp-v1.0", nullable=False)
    purposes: Mapped[list] = mapped_column(JSON, default=list, server_default=text("'[]'"), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="granted", nullable=False)  # granted, withdrawn
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    notice_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    granted_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    withdrawn_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

