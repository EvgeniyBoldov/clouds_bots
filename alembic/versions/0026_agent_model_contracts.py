"""Match agent dialog and model identifiers to their runtime contracts."""

import sqlalchemy as sa

from alembic import op

revision = "0026_agent_model_contracts"
down_revision = "0025_dialog_context"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE agent_conversations DROP CONSTRAINT IF EXISTS agent_conversations_agent_id_chat_id_key")
    op.alter_column("agent_passes", "model", existing_type=sa.String(200), type_=sa.String(255))


def downgrade():
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM agent_passes WHERE length(model) > 200) THEN
                RAISE EXCEPTION 'Downgrade across 0026 would truncate stored model names';
            END IF;
        END
        $$
    """.strip())
    op.alter_column("agent_passes", "model", existing_type=sa.String(255), type_=sa.String(200))
    op.create_unique_constraint("agent_conversations_agent_id_chat_id_key", "agent_conversations", ["agent_id", "chat_id"])
