"""Add conversation state JSON column."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0003_conversation_state"
down_revision = "0002_auth_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if "conversations" in insp.get_table_names():
        columns = [c["name"] for c in insp.get_columns("conversations")]
        if "state" not in columns:
            op.add_column("conversations", sa.Column("state", sa.JSON(), nullable=False, server_default="{}"))


def downgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if "conversations" in insp.get_table_names():
        columns = [c["name"] for c in insp.get_columns("conversations")]
        if "state" in columns:
            op.drop_column("conversations", "state")
