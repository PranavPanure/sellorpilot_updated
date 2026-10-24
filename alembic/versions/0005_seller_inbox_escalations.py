"""Add seller inbox escalation, takeover, internal notes, and canned replies.

Revision ID: 0005_seller_inbox_escalations
Revises: 0004_order_idempotency
Create Date: 2026-10-24
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0005_seller_inbox_escalations"
down_revision = "0004_order_idempotency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    tables = insp.get_table_names()

    if "conversations" in tables:
        columns = [c["name"] for c in insp.get_columns("conversations")]
        if "bot_paused" not in columns:
            op.add_column("conversations", sa.Column("bot_paused", sa.Boolean(), nullable=False, server_default=sa.false()))
        if "bot_paused_at" not in columns:
            op.add_column("conversations", sa.Column("bot_paused_at", sa.DateTime(), nullable=True))
        if "bot_paused_by" not in columns:
            op.add_column("conversations", sa.Column("bot_paused_by", sa.String(128), nullable=True))
        if "escalated_at" not in columns:
            op.add_column("conversations", sa.Column("escalated_at", sa.DateTime(), nullable=True))
        if "escalation_reason" not in columns:
            op.add_column("conversations", sa.Column("escalation_reason", sa.String(255), nullable=True))

    if "conversation_notes" not in tables:
        op.create_table(
            "conversation_notes",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("tenant_id", sa.String(64), nullable=False),
            sa.Column("conversation_id", sa.Integer(), nullable=False),
            sa.Column("author", sa.String(128), nullable=False),
            sa.Column("text", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_conversation_notes_tenant_id", "conversation_notes", ["tenant_id"])
        op.create_index("ix_conversation_notes_conversation_id", "conversation_notes", ["conversation_id"])

    if "canned_replies" not in tables:
        op.create_table(
            "canned_replies",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("tenant_id", sa.String(64), nullable=False),
            sa.Column("shortcut", sa.String(64), nullable=False),
            sa.Column("title", sa.String(128), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("category", sa.String(64), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_canned_replies_tenant_shortcut", "canned_replies", ["tenant_id", "shortcut"], unique=True)
        op.create_index("ix_canned_replies_shortcut", "canned_replies", ["shortcut"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    tables = insp.get_table_names()

    if "canned_replies" in tables:
        op.drop_table("canned_replies")

    if "conversation_notes" in tables:
        op.drop_table("conversation_notes")

    if "conversations" in tables:
        columns = [c["name"] for c in insp.get_columns("conversations")]
        for col in ["escalation_reason", "escalated_at", "bot_paused_by", "bot_paused_at", "bot_paused"]:
            if col in columns:
                op.drop_column("conversations", col)
