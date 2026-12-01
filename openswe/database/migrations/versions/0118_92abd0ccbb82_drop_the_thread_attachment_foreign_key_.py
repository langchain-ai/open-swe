"""Drop the thread_attachment foreign key to thread.

A message's attachments are stored as it is sent, under the thread's id, and the
transcript's ``thread`` table no longer gets a row for a new thread; the thread's
attachments are deleted with the thread instead (``ThreadAttachments.forget``).
"""

from alembic import op

revision = "92abd0ccbb82"
down_revision = "d7210293905c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE IF EXISTS thread_attachment "
        "DROP CONSTRAINT IF EXISTS thread_attachment_thread_id_fkey"
    )


def downgrade() -> None:
    raise NotImplementedError
