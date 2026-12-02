"""Add admin test chats with no BotX account."""

from alembic import op

from gateway.backend.models import BotTestChat

revision = "0015_bot_test_chats"
down_revision = "0014_external_system_protocol"
branch_labels = None
depends_on = None


def upgrade():
    BotTestChat.__table__.create(op.get_bind(), checkfirst=True)
    for table in ("agent_conversations", "kopatych_runs"):
        op.alter_column(table, "bot_id", nullable=True)


def downgrade():
    for table in ("agent_conversations", "kopatych_runs"):
        op.execute(f"DELETE FROM {table} WHERE bot_id IS NULL")
        op.alter_column(table, "bot_id", nullable=False)
    op.drop_table("bot_test_chats")
