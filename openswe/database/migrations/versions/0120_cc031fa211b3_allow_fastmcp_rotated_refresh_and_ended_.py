"""Allow FastMCP's rotated-refresh-token and ended-grant OAuth collections.

FastMCP 4.2.7+ stores rotated refresh tokens and ended-grant markers in
``mcp-rotated-refresh-tokens`` and ``mcp-ended-grants``. Expanding the
``mcp_oauth_entry`` collection check constraint lets ``SealedStore`` persist
and read them alongside the existing collections.
"""

from alembic import op

revision = "cc031fa211b3"
down_revision = "a4be1de435e0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE mcp_oauth_entry DROP CONSTRAINT IF EXISTS mcp_oauth_entry_collection_check"
    )
    op.execute("""
        ALTER TABLE mcp_oauth_entry ADD CONSTRAINT mcp_oauth_entry_collection_check
            CHECK (collection IN (
                'mcp-oauth-proxy-clients',
                'mcp-oauth-transactions',
                'mcp-authorization-codes',
                'mcp-upstream-tokens',
                'mcp-refresh-tokens',
                'mcp-rotated-refresh-tokens',
                'mcp-ended-grants',
                'mcp-jti-mappings',
                'mcp-consent-csrf-tokens'
            )) NOT VALID
    """)
    op.execute("ALTER TABLE mcp_oauth_entry VALIDATE CONSTRAINT mcp_oauth_entry_collection_check")


def downgrade() -> None:
    raise NotImplementedError
