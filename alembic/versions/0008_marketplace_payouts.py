"""Add the marketplace payout ledger, findings and settings.

Revision ID: 0008_marketplace_payouts
Revises: 0007_product_variants_and_ecommerce_providers
Create Date: 2026-12-24
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0008_marketplace_payouts"
down_revision = "0007_product_variants_and_ecommerce_providers"
branch_labels = None
depends_on = None

TABLES = ("payout_uploads", "payout_orders", "payout_entries", "payout_findings", "payout_settings")


def _base() -> list[sa.Column]:
    return [
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.String(64), nullable=False, server_default=sa.text("'default'")),
    ]


def upgrade() -> None:
    # 0001 builds a fresh database from live metadata, so these may already exist.
    existing = set(inspect(op.get_bind()).get_table_names())
    columns: dict[str, list] = {
        "payout_uploads": [
            sa.Column("marketplace", sa.String(24), nullable=False),
            sa.Column("report_type", sa.String(24), nullable=False),
            sa.Column("filename", sa.String(255), nullable=False),
            sa.Column("rows_read", sa.Integer(), nullable=False),
            sa.Column("rows_new", sa.Integer(), nullable=False),
            sa.Column("rows_skipped", sa.Integer(), nullable=False),
            sa.Column("sums_verified", sa.Boolean(), nullable=False),
            sa.Column("warnings", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        ],
        "payout_orders": [
            sa.Column("marketplace", sa.String(24), nullable=False),
            sa.Column("sub_order_no", sa.String(64), nullable=False),
            sa.Column("sku", sa.String(128), nullable=True),
            sa.Column("product_name", sa.String(255), nullable=True),
            sa.Column("quantity", sa.Integer(), nullable=False),
            sa.Column("order_date", sa.Date(), nullable=True),
            sa.Column("status", sa.String(48), nullable=True),
            sa.Column("price_paise", sa.BigInteger(), nullable=True),
            sa.Column("return_type", sa.String(24), nullable=True),
            sa.Column("return_status", sa.String(48), nullable=True),
            sa.Column("return_created_on", sa.Date(), nullable=True),
            sa.Column("return_received_on", sa.Date(), nullable=True),
            sa.UniqueConstraint("tenant_id", "marketplace", "sub_order_no", name="uq_payout_orders_line"),
        ],
        "payout_entries": [
            sa.Column("entry_key", sa.String(64), nullable=False),
            sa.Column("upload_id", sa.Integer(), sa.ForeignKey("payout_uploads.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("source_row", sa.Integer(), nullable=False),
            sa.Column("marketplace", sa.String(24), nullable=False),
            sa.Column("sub_order_no", sa.String(64), nullable=False),
            sa.Column("transaction_id", sa.String(128), nullable=True),
            sa.Column("payment_date", sa.Date(), nullable=False),
            sa.Column("settled_paise", sa.BigInteger(), nullable=False),
            sa.Column("lines", sa.JSON(), nullable=False),
            sa.UniqueConstraint("tenant_id", "entry_key", name="uq_payout_entries_key"),
        ],
        "payout_findings": [
            sa.Column("finding_key", sa.String(160), nullable=False),
            sa.Column("kind", sa.String(32), nullable=False),
            sa.Column("strength", sa.String(12), nullable=False),
            sa.Column("sub_order_no", sa.String(64), nullable=False),
            sa.Column("amount_paise", sa.BigInteger(), nullable=False),
            sa.Column("deadline", sa.Date(), nullable=True),
            sa.Column("evidence", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("credited_paise", sa.BigInteger(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("tenant_id", "finding_key", name="uq_payout_findings_key"),
        ],
        "payout_settings": [
            sa.Column("claim_window_days", sa.Integer(), nullable=False),
            sa.Column("payout_wait_days", sa.Integer(), nullable=False),
            sa.Column("digest_chat_id", sa.Text(), nullable=True),
            sa.Column("link_code_hash", sa.String(64), nullable=True),
            sa.Column("link_code_expires_at", sa.DateTime(), nullable=True),
            sa.Column("last_checked_on", sa.Date(), nullable=True),
            sa.Column("last_digest_on", sa.Date(), nullable=True),
            sa.UniqueConstraint("tenant_id", name="uq_payout_settings_tenant"),
        ],
    }
    for table in TABLES:
        if table in existing:
            continue
        op.create_table(table, *_base(), *columns[table])
        op.create_index(f"ix_{table}_tenant_id", table, ["tenant_id"])
        if table == "payout_entries":
            op.create_index("ix_payout_entries_sub_order_no", table, ["sub_order_no"])
        if table == "payout_findings":
            op.create_index("ix_payout_findings_status", table, ["status"])


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_table(table)
