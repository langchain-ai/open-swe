"""Clear legacy personal automation model pins"""

from alembic import op

revision = "49d3760c59f9"
down_revision = ["4838bb34b92a", "cc031fa211b3"]
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute(
        "UPDATE automation SET model = 'Default', effort = NULL "
        "WHERE NOT system AND (model IS DISTINCT FROM 'Default' OR effort IS NOT NULL)"
    )


def downgrade() -> None:
    raise NotImplementedError
