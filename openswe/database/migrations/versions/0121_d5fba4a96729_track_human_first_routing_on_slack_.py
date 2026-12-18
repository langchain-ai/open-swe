"""Track human-first routing on Slack threads"""

from alembic import op

revision = "d5fba4a96729"
down_revision = ["4838bb34b92a", "cc031fa211b3"]
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '1min'")
    op.execute("ALTER TABLE slack_thread ADD COLUMN listening_turn jsonb")


def downgrade() -> None:
    raise NotImplementedError
