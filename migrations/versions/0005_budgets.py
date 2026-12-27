"""Store per-scope AI limits and per-attempt usage without request content."""

from alembic import op

revision = "0005_budgets"
down_revision = "0004_analytics"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Legacy installations may have already created these tables from metadata.
    op.execute("""
        CREATE TABLE IF NOT EXISTS ai_budgets (
            scope VARCHAR(12) NOT NULL, target_id INTEGER NOT NULL,
            daily_usd NUMERIC(18,6), monthly_usd NUMERIC(18,6),
            input_per_million NUMERIC(18,6), output_per_million NUMERIC(18,6),
            warned_day DATE, warned_month DATE, PRIMARY KEY (scope, target_id)
        )
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS ai_usage (
            id BIGSERIAL PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL,
            agent_id INTEGER NOT NULL, account_id INTEGER,
            purpose VARCHAR(24) NOT NULL, status VARCHAR(12) NOT NULL,
            input_tokens BIGINT, output_tokens BIGINT,
            input_per_million NUMERIC(18,6), output_per_million NUMERIC(18,6),
            cost_usd NUMERIC(30,12), held_usd NUMERIC(30,12)
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_ai_usage_created_at ON ai_usage (created_at)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_ai_usage_agent_time ON ai_usage (agent_id, created_at)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_ai_usage_account_time ON ai_usage (account_id, created_at)")


def downgrade() -> None:
    op.drop_table("ai_usage")
    op.drop_table("ai_budgets")
