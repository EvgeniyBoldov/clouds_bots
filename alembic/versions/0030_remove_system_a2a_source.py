"""Remove system-level A2A source and retire incoming callback keys."""

import sqlalchemy as sa
from alembic import op

revision = "0030_remove_system_a2a_source"
down_revision = "0029_grant_directory_profile"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM kopatych_runs
                       WHERE delivery_mode = 'push' AND run_id IS NOT NULL AND NOT terminal)
            THEN RAISE EXCEPTION 'Finish active push assignments before removing callbacks';
            END IF;
        END $$
    """)
    op.execute("""
        UPDATE bot_system_accesses AS access SET source = system.a2a_source
        FROM notification_integrations AS system
        WHERE access.system_id = system.id AND access.source IS NULL AND system.a2a_source IS NOT NULL
    """)
    op.execute("UPDATE kopatych_runs SET delivery_mode = 'poll' WHERE delivery_mode = 'push' AND run_id IS NULL")
    op.execute("""
        UPDATE notification_tokens SET revoked_at = now()
        WHERE purpose IN ('assignment_events', 'a2a_results') AND revoked_at IS NULL
    """)
    op.drop_column("notification_integrations", "a2a_source")


def downgrade() -> None:
    op.add_column("notification_integrations", sa.Column("a2a_source", sa.String(97)))
