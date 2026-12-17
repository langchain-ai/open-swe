"""Add automation icons"""

from alembic import op

revision = "174f495f6207"
down_revision = "49d3760c59f9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '1min'")
    op.execute("ALTER TABLE automation ADD COLUMN IF NOT EXISTS icon text")


def downgrade() -> None:
    raise NotImplementedError
