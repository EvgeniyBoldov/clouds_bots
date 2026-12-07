"""Retention: timestamp inbound deduplication rows and index time-based scans."""

from alembic import op

revision = "0022_retention"
down_revision = "0021_work_requests"
branch_labels = None
depends_on = None


def upgrade():
    # The deduplication cache needs a timestamp to expire rows; existing rows
    # get the migration time and are kept for one full retention window.
    op.execute(
        "ALTER TABLE inbound_events ADD COLUMN IF NOT EXISTS created_at "
        "TIMESTAMPTZ NOT NULL DEFAULT now()"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_inbound_events_created_at "
        "ON inbound_events (created_at)"
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_jobs_created_at ON jobs (created_at)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_agent_events_created_at ON agent_events (created_at)"
    )


def downgrade():
    op.execute("DROP INDEX IF EXISTS ix_agent_events_created_at")
    op.execute("DROP INDEX IF EXISTS ix_jobs_created_at")
    op.execute("DROP INDEX IF EXISTS ix_inbound_events_created_at")
    op.execute("ALTER TABLE inbound_events DROP COLUMN IF EXISTS created_at")
