"""Add automation skill attachments"""

from alembic import op

revision = "4838bb34b92a"
down_revision = "a4be1de435e0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE automation ADD COLUMN attached_skill jsonb")
    op.execute(
        "ALTER TABLE automation ADD CONSTRAINT automation_attached_skill_private "
        "CHECK (attached_skill IS NULL OR (NOT system AND NOT admin_thread)) NOT VALID"
    )


def downgrade() -> None:
    raise NotImplementedError
