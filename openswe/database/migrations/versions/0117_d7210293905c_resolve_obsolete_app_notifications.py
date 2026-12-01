"""Resolve obsolete app notifications"""

from alembic import op

revision = "d7210293905c"
down_revision = "d3750472706e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '1min'")
    op.execute("ALTER TABLE app_notification ADD COLUMN IF NOT EXISTS resolved_at timestamptz")


def downgrade() -> None:
    raise NotImplementedError
