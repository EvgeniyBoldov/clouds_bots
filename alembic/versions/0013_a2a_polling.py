"""Resume polling for submitted A2A tasks created before the switch."""

from alembic import op

revision = "0013_a2a_polling"
down_revision = "0012_external_a2a_agents"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        UPDATE agent_actions SET payload = payload || '{"recover_before_polling": true}'::jsonb
        WHERE kind = 'submit_task' AND status IN ('pending', 'processing', 'failed') AND attempts > 0
    """)
    op.execute("""
        INSERT INTO agent_actions
            (pass_id, conversation_id, kind, dedup_key, task_id, bot_id, chat_id, payload)
        SELECT pass_id, conversation_id, 'poll_task', 'poll:' || task_id, task_id, bot_id, chat_id, '{}'::jsonb
        FROM agent_tasks
        WHERE status = 'submitted' AND pass_id IS NOT NULL
        ON CONFLICT (dedup_key) DO NOTHING
    """)


def downgrade():
    op.execute("UPDATE agent_actions SET payload = payload - 'recover_before_polling' WHERE kind = 'submit_task'")
    op.execute("UPDATE agent_tasks SET status = 'submitted', result = NULL, finished_at = NULL WHERE status = 'poll_failed'")
    op.execute("DELETE FROM agent_actions WHERE kind = 'poll_task'")
