"""initial gateway schema"""
from alembic import op
from gateway.backend.models import Base

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None

def upgrade():
    bind = op.get_bind()
    # Later revisions explicitly create these tables.
    tables = [table for table in Base.metadata.sorted_tables
              if table.name not in {"chat_history_resets", "bot_system_accesses"}]
    Base.metadata.create_all(bind=bind, tables=tables)

def downgrade():
    bind = op.get_bind()
    Base.metadata.drop_all(bind=bind)
