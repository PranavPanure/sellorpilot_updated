"""Add product variants and ecommerce provider fields.

Revision ID: 0007_product_variants_and_ecommerce_providers
Revises: 0006_plans_subscriptions_billing
Create Date: 2026-10-24
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0007_product_variants_and_ecommerce_providers"
down_revision = "0006_plans_subscriptions_billing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    tables = insp.get_table_names()

    # 1. Create product_variants table
    if "product_variants" not in tables:
        op.create_table(
            "product_variants",
            sa.Column("id", sa.String(64), primary_key=True, nullable=False),
            sa.Column("tenant_id", sa.String(64), nullable=False, server_default=sa.text("'default'")),
            sa.Column("product_id", sa.String(64), nullable=False),
            sa.Column("external_variant_id", sa.String(128), nullable=True),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("sku", sa.String(128), nullable=True),
            sa.Column("price", sa.Float(), nullable=False),
            sa.Column("size", sa.String(64), nullable=True),
            sa.Column("color", sa.String(64), nullable=True),
            sa.Column("quantity", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("low_stock_threshold", sa.Integer(), nullable=False, server_default=sa.text("3")),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_product_variants_tenant_id", "product_variants", ["tenant_id"])
        op.create_index("ix_product_variants_product_id", "product_variants", ["product_id"])
        op.create_index("ix_product_variants_external_variant_id", "product_variants", ["external_variant_id"])
        op.create_index("ix_product_variants_sku", "product_variants", ["sku"])
        op.create_index("ix_product_variants_size", "product_variants", ["size"])
        op.create_index("ix_product_variants_color", "product_variants", ["color"])

    # 2. Add columns to products
    if "products" in tables:
        product_cols = [c["name"] for c in insp.get_columns("products")]
        if "external_platform" not in product_cols:
            op.add_column("products", sa.Column("external_platform", sa.String(32), nullable=True))
        if "external_id" not in product_cols:
            op.add_column("products", sa.Column("external_id", sa.String(128), nullable=True))
            op.create_index("ix_products_external_id", "products", ["external_id"])

    # 3. Add columns to orders
    if "orders" in tables:
        order_cols = [c["name"] for c in insp.get_columns("orders")]
        if "variant_id" not in order_cols:
            op.add_column("orders", sa.Column("variant_id", sa.String(64), nullable=True))
        if "external_order_id" not in order_cols:
            op.add_column("orders", sa.Column("external_order_id", sa.String(128), nullable=True))
            op.create_index("ix_orders_external_order_id", "orders", ["external_order_id"])

    # 4. Add columns to tenants using batch mode for SQLite constraint compatibility
    if "tenants" in tables:
        tenant_cols = [c["name"] for c in insp.get_columns("tenants")]
        if "shopify_shop_domain" not in tenant_cols:
            with op.batch_alter_table("tenants") as batch_op:
                batch_op.add_column(sa.Column("shopify_shop_domain", sa.String(128), nullable=True))
                batch_op.create_unique_constraint("uq_tenants_shopify_shop_domain", ["shopify_shop_domain"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    tables = insp.get_table_names()

    if "tenants" in tables:
        tenant_cols = [c["name"] for c in insp.get_columns("tenants")]
        if "shopify_shop_domain" in tenant_cols:
            with op.batch_alter_table("tenants") as batch_op:
                batch_op.drop_column("shopify_shop_domain")

    if "orders" in tables:
        order_cols = [c["name"] for c in insp.get_columns("orders")]
        if "external_order_id" in order_cols:
            op.drop_index("ix_orders_external_order_id", table_name="orders")
            op.drop_column("orders", "external_order_id")
        if "variant_id" in order_cols:
            op.drop_column("orders", "variant_id")

    if "products" in tables:
        product_cols = [c["name"] for c in insp.get_columns("products")]
        if "external_id" in product_cols:
            op.drop_index("ix_products_external_id", table_name="products")
            op.drop_column("products", "external_id")
        if "external_platform" in product_cols:
            op.drop_column("products", "external_platform")

    if "product_variants" in tables:
        op.drop_table("product_variants")
