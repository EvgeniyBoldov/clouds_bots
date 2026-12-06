"""Persist externally started work and scope A2A submissions to it."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0021_work_requests"
down_revision = "0020_connection_transport"
branch_labels = None
depends_on = None


def upgrade():
    # Fresh installs can already have the table through revision 0001's metadata.
    op.create_table(
        "work_requests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "integration_id", sa.Integer(),
            sa.ForeignKey("notification_integrations.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column(
            "internal_bot_id", sa.Uuid(),
            sa.ForeignKey("internal_bots.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column(
            "bot_id", sa.Uuid(), sa.ForeignKey("bots.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("launch_key", sa.String(255), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("chat_id", sa.Uuid()),
        sa.Column("a2a_system_id", sa.Integer(), nullable=False),
        sa.Column("a2a_url", sa.Text(), nullable=False),
        sa.Column("parameters", postgresql.JSONB(), nullable=False),
        sa.Column("members", postgresql.JSONB(), nullable=False),
        sa.Column("credentials", sa.Text(), nullable=False),
        sa.Column("error", sa.String(100)),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("integration_id", "launch_key", name="uq_work_requests_launch"),
        sa.UniqueConstraint("bot_id", "chat_id", name="uq_work_requests_chat"),
        if_not_exists=True,
    )
    op.execute("ALTER TABLE agent_tasks ADD COLUMN IF NOT EXISTS work_request_id UUID")


def downgrade():
    op.drop_column("agent_tasks", "work_request_id")
    op.drop_table("work_requests")
