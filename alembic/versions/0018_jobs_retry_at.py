"""Delayed retries for queued jobs when BotX is unavailable."""

from alembic import op

revision = "0018_jobs_retry_at"
down_revision = "0017_sender_names"
branch_labels = None
depends_on = None


def upgrade():
    # Fresh installs create the current model metadata in 0001.
    op.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS retry_at TIMESTAMPTZ")


def downgrade():
    op.execute("ALTER TABLE jobs DROP COLUMN IF EXISTS retry_at")
