"""Add plans, tenant subscriptions, and monthly usage limits.

Revision ID: 0006_plans_subscriptions_billing
Revises: 0005_seller_inbox_escalations
Create Date: 2026-10-24
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0006_plans_subscriptions_billing"
down_revision = "0005_seller_inbox_escalations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    tables = insp.get_table_names()

    if "tenant_subscriptions" not in tables:
        op.create_table(
            "tenant_subscriptions",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("tenant_id", sa.String(64), nullable=False),
            sa.Column("plan_id", sa.String(64), nullable=False, server_default=sa.text("'starter'")),
            sa.Column("status", sa.String(32), nullable=False, server_default=sa.text("'trialing'")),
            sa.Column("razorpay_subscription_id", sa.String(128), nullable=True),
            sa.Column("razorpay_plan_id", sa.String(128), nullable=True),
            sa.Column("trial_starts_at", sa.DateTime(), nullable=False),
            sa.Column("trial_ends_at", sa.DateTime(), nullable=False),
            sa.Column("current_period_start", sa.DateTime(), nullable=True),
            sa.Column("current_period_end", sa.DateTime(), nullable=True),
            sa.Column("cancel_at_period_end", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("cancelled_at", sa.DateTime(), nullable=True),
            sa.Column("halted_at", sa.DateTime(), nullable=True),
            sa.Column("last_payment_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_tenant_subscriptions_tenant_id", "tenant_subscriptions", ["tenant_id"], unique=True)
        op.create_index(
            "ix_tenant_subscriptions_razorpay_subscription_id",
            "tenant_subscriptions",
            ["razorpay_subscription_id"],
            unique=True,
        )

    if "tenant_monthly_usage" not in tables:
        op.create_table(
            "tenant_monthly_usage",
            sa.Column("tenant_id", sa.String(64), nullable=False),
            sa.Column("billing_cycle", sa.String(7), nullable=False),
            sa.Column("conversation_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("llm_call_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("tenant_id", "billing_cycle", name="pk_tenant_monthly_usage"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    tables = insp.get_table_names()

    if "tenant_monthly_usage" in tables:
        op.drop_table("tenant_monthly_usage")

    if "tenant_subscriptions" in tables:
        op.drop_index("ix_tenant_subscriptions_razorpay_subscription_id", table_name="tenant_subscriptions")
        op.drop_index("ix_tenant_subscriptions_tenant_id", table_name="tenant_subscriptions")
        op.drop_table("tenant_subscriptions")
