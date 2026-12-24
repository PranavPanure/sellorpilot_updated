"""Marketplace payout ledger, findings and claim tracking.

Every amount is a whole number of paise. Floats drift, and a one-paisa drift in a
payout check is a false "you were underpaid". Buyer details are never stored here:
the parser reads an allowlist of columns and drops everything else.
"""
from datetime import date, datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, Date, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from core.time import utcnow
from db.base import Base
from db.pii import EncryptedPII
from db.tenant_scope import TenantScopedMixin


class PayoutUploadORM(TenantScopedMixin, Base):
    """One accepted report file. The file itself is not kept."""
    __tablename__ = "payout_uploads"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    marketplace: Mapped[str] = mapped_column(String(24), nullable=False)
    report_type: Mapped[str] = mapped_column(String(24), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    rows_read: Mapped[int] = mapped_column(Integer, nullable=False)
    rows_new: Mapped[int] = mapped_column(Integer, nullable=False)
    rows_skipped: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # False when charges do not add up to the settlement across the file, which means
    # its columns are not fully understood and per-row sums must not be trusted.
    sums_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    warnings: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class PayoutOrderORM(TenantScopedMixin, Base):
    """A marketplace sub-order: what was sold, and what became of it."""
    __tablename__ = "payout_orders"
    __table_args__ = (UniqueConstraint("tenant_id", "marketplace", "sub_order_no", name="uq_payout_orders_line"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    marketplace: Mapped[str] = mapped_column(String(24), nullable=False)
    sub_order_no: Mapped[str] = mapped_column(String(64), nullable=False)
    sku: Mapped[str | None] = mapped_column(String(128), nullable=True)
    product_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    quantity: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    order_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str | None] = mapped_column(String(48), nullable=True)
    price_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    return_type: Mapped[str | None] = mapped_column(String(24), nullable=True)
    return_status: Mapped[str | None] = mapped_column(String(48), nullable=True)
    return_created_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    return_received_on: Mapped[date | None] = mapped_column(Date, nullable=True)


class PayoutEntryORM(TenantScopedMixin, Base):
    """One payment-file row, with each charge kept as its own signed amount."""
    __tablename__ = "payout_entries"
    __table_args__ = (UniqueConstraint("tenant_id", "entry_key", name="uq_payout_entries_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entry_key: Mapped[str] = mapped_column(String(64), nullable=False)
    upload_id: Mapped[int] = mapped_column(ForeignKey("payout_uploads.id", ondelete="CASCADE"), nullable=False)
    source_row: Mapped[int] = mapped_column(Integer, nullable=False)
    marketplace: Mapped[str] = mapped_column(String(24), nullable=False)
    sub_order_no: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    transaction_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    payment_date: Mapped[date] = mapped_column(Date, nullable=False)
    settled_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    lines: Mapped[dict[str, int]] = mapped_column(JSON, default=dict, nullable=False)


class PayoutFindingORM(TenantScopedMixin, Base):
    """A discrepancy worth the seller's attention, with the rows that show it."""
    __tablename__ = "payout_findings"
    __table_args__ = (UniqueConstraint("tenant_id", "finding_key", name="uq_payout_findings_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    finding_key: Mapped[str] = mapped_column(String(160), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    strength: Mapped[str] = mapped_column(String(12), nullable=False)
    sub_order_no: Mapped[str] = mapped_column(String(64), nullable=False)
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    deadline: Mapped[date | None] = mapped_column(Date, nullable=True)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="open", index=True, nullable=False)
    credited_paise: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class PayoutSettingsORM(TenantScopedMixin, Base):
    """Per-seller rules and the Telegram chat the digest goes to."""
    __tablename__ = "payout_settings"
    __table_args__ = (UniqueConstraint("tenant_id", name="uq_payout_settings_tenant"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    claim_window_days: Mapped[int] = mapped_column(Integer, default=7, nullable=False)
    payout_wait_days: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    digest_chat_id: Mapped[str | None] = mapped_column(EncryptedPII(), nullable=True)
    link_code_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    link_code_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_checked_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    last_digest_on: Mapped[date | None] = mapped_column(Date, nullable=True)
