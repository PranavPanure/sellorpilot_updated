"""Add idempotency_key to orders table.

Revision ID: 0004_order_idempotency
Revises: 0003_conversation_state
Create Date: 2026-10-24
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0004_order_idempotency"
down_revision = "0003_conversation_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if "orders" in insp.get_table_names():
        columns = [c["name"] for c in insp.get_columns("orders")]
        if "idempotency_key" not in columns:
            op.add_column("orders", sa.Column("idempotency_key", sa.String(128), nullable=True))
            op.create_index("ix_orders_tenant_idempotency", "orders", ["tenant_id", "idempotency_key"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if "orders" in insp.get_table_names():
        columns = [c["name"] for c in insp.get_columns("orders")]
        if "idempotency_key" in columns:
            op.drop_index("ix_orders_tenant_idempotency", table_name="orders")
            op.drop_column("orders", "idempotency_key")
