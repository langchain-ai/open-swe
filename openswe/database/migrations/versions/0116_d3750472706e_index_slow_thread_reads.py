"""Index thread text search, root task calls and transcript message ids.

The dashboard's thread text search recomputed every thread's searchable text
and compared it with ``strpos`` and ``word_similarity``, which no index serves,
so a search across a broad filter read the whole ``thread_index`` and often hit
its 15s timeout. ``thread_search_text`` names that text once so a trigram index
can hold it; ``ThreadSearch`` matches it with ``LIKE`` and ``<%``, which the
index answers.

Listing a thread's subagents read every tool call the thread ever made to find
its few root ``task`` calls; a partial index holds just those, in the order the
listing reads them.

Resuming a run asks which of its input messages the transcript already
recorded, which read every event of the thread and its payload; a partial
expression index holds just the message ids of the two event types it asks
about.
"""

from alembic import op
from sqlalchemy import text

revision = "d3750472706e"
down_revision = "b504e4d33201"
branch_labels = None
depends_on = None

_TITLE = """(CASE
        WHEN jsonb_typeof(metadata->'title') = 'string' AND btrim(metadata->>'title') <> ''
            THEN metadata->>'title'
        WHEN metadata->>'kind' = 'reviewer' THEN coalesce('Review: ' || nullif(concat_ws(' ',
            CASE WHEN jsonb_typeof(metadata->'pr'->'number') = 'number'
                THEN '#' || (metadata->'pr'->>'number') END,
            nullif(btrim(metadata->'pr'->>'title'), '')), ''), 'Review: pending')
        ELSE 'Untitled agent'
    END)"""
_VALUES = "(SELECT string_agg(v #>> '{{}}', ' ') FROM jsonb_path_query(metadata, '{path}') AS v)"


def upgrade() -> None:
    schema = op.get_context().opts["version_table_schema"]
    quoted = op.get_bind().dialect.identifier_preparer.quote_schema(schema)
    op.execute(
        f"""CREATE OR REPLACE FUNCTION {quoted}.thread_search_text(metadata jsonb) RETURNS text
        LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
        SELECT lower(concat_ws(' ',
            {_TITLE},
            metadata->>'repo_owner', metadata->>'repo_name',
            (metadata->>'repo_owner') || '/' || (metadata->>'repo_name'),
            (metadata->'repo'->>'owner') || '/' || (metadata->'repo'->>'name'),
            metadata->>'branch_name', metadata->>'base_branch',
            metadata->>'pr_url', metadata->>'pr_number',
            {_VALUES.format(path="lax $.repo.*")}, {_VALUES.format(path="lax $.pr.*")},
            {_VALUES.format(path="lax $.pull_requests[*].*")}))
        $$"""
    )
    indexes = {
        "thread_index_search_text": (
            f"ON {quoted}.thread_index "
            f"USING gin ({quoted}.thread_search_text(metadata) public.gin_trgm_ops)"
        ),
        "thread_tool_call_root_task_idx": (
            f"ON {quoted}.thread_tool_call (thread_id, started_at, tool_call_id) "
            "WHERE name = 'task' AND namespace = '{}'"
        ),
        "thread_event_message_id_idx": (
            f"ON {quoted}.thread_event (thread_id, (payload->>'message_id')) "
            "WHERE event_type IN ('turn.requested', 'message.completed')"
        ),
    }
    with op.get_context().autocommit_block():
        op.execute("SET statement_timeout = '30min'")
        try:
            for name, definition in indexes.items():
                valid = op.get_bind().scalar(
                    text(
                        "SELECT indisvalid FROM pg_index JOIN pg_class ON pg_class.oid = indexrelid "
                        "JOIN pg_namespace ON pg_namespace.oid = relnamespace "
                        "WHERE nspname = :schema AND relname = :name"
                    ),
                    {"schema": schema, "name": name},
                )
                if valid:
                    continue
                op.execute("SET lock_timeout = '5s'")
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {quoted}.{name}")
                op.execute("SET lock_timeout = '0'")
                op.execute(f"CREATE INDEX CONCURRENTLY {name} {definition}")
        finally:
            op.execute("RESET lock_timeout")
            op.execute("RESET statement_timeout")


def downgrade() -> None:
    raise NotImplementedError
