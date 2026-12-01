"""Drop Robin's transcript event log and the offloaded-blob store.

A thread's state, which clients read with useStream, is the only copy of its
conversation, so nothing reads or writes the event log or its projections any
more, and nothing reads ``thread_blob``. ``thread_attachment`` stays: it keeps
the files people attach to their messages.
"""

from alembic import op

revision = "a4be1de435e0"
down_revision = "92abd0ccbb82"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE IF EXISTS thread_attachment "
        "DROP CONSTRAINT IF EXISTS thread_attachment_thread_id_fkey"
    )
    op.execute(
        "DROP TABLE IF EXISTS thread_tool_output, thread_tool_call, thread_message, "
        "thread_turn_checkpoint, thread_turn, thread_command_receipt, thread_event, thread, "
        "thread_blob"
    )


def downgrade() -> None:
    raise NotImplementedError
