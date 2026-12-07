"""Track tenant setting changes for request-local settings caching.

Revision ID: 0008_tenant_settings_updated_at
Revises: 0007_product_variants_and_ecommerce_providers
Create Date: 2026-12-06
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0008_tenant_settings_updated_at"
down_revision = "0007_product_variants_and_ecommerce_providers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = inspect(op.get_bind())
    if "tenants" in inspector.get_table_names():
        columns = {column["name"] for column in inspector.get_columns("tenants")}
        if "updated_at" not in columns:
            op.add_column("tenants", sa.Column("updated_at", sa.DateTime(), nullable=True))
            op.execute("UPDATE tenants SET updated_at = created_at WHERE updated_at IS NULL")
            with op.batch_alter_table("tenants") as batch:
                batch.alter_column(
                    "updated_at",
                    existing_type=sa.DateTime(),
                    nullable=False,
                    server_default=sa.func.current_timestamp(),
                )


def downgrade() -> None:
    inspector = inspect(op.get_bind())
    if "tenants" in inspector.get_table_names():
        columns = {column["name"] for column in inspector.get_columns("tenants")}
        if "updated_at" in columns:
            op.drop_column("tenants", "updated_at")
