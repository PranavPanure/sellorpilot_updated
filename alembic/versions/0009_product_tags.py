"""Store catalog tags for tenant-specific agent retrieval.

Revision ID: 0009_product_tags
Revises: 0008_tenant_settings_updated_at
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0009_product_tags"
down_revision = "0008_tenant_settings_updated_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = inspect(op.get_bind())
    if "products" in inspector.get_table_names():
        columns = {column["name"] for column in inspector.get_columns("products")}
        if "tags" not in columns:
            op.add_column(
                "products",
                sa.Column("tags", sa.JSON(), nullable=False, server_default="[]"),
            )


def downgrade() -> None:
    inspector = inspect(op.get_bind())
    if "products" in inspector.get_table_names():
        columns = {column["name"] for column in inspector.get_columns("products")}
        if "tags" in columns:
            op.drop_column("products", "tags")
