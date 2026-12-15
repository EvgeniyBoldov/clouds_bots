"""Keep the last history reset independently of callback retention."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0027_chat_history_resets"
down_revision = "0026_agent_model_contracts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chat_history_resets",
        sa.Column("bot_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("chat_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("job_id", sa.Integer(), nullable=False),
    )
    op.execute("""
        INSERT INTO chat_history_resets (bot_id, chat_id, job_id)
        SELECT jobs.bot_id, jobs.chat_id, max(jobs.id)
        FROM jobs
        JOIN inbound_events ON inbound_events.bot_id = jobs.bot_id
            AND inbound_events.chat_id = jobs.chat_id
            AND inbound_events.message_id = jobs.payload->>'message_id'
        WHERE inbound_events.payload->>'history_cleared' = 'true'
            AND jobs.payload->>'command' = '/clear'
        GROUP BY jobs.bot_id, jobs.chat_id
    """)


def downgrade() -> None:
    op.drop_table("chat_history_resets")
