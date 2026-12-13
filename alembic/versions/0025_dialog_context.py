"""Fence agent work queued before a dialog reset."""

from alembic import op

revision = "0025_dialog_context"
down_revision = "0024_a2a_input"
branch_labels = None
depends_on = None

TABLES = ("agent_conversations", "agent_events", "agent_tasks")


def upgrade():
    # Fresh installs can already have current ORM columns from the initial revision.
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS context_version INTEGER NOT NULL DEFAULT 0")


def downgrade():
    for table in reversed(TABLES):
        op.drop_column(table, "context_version")
