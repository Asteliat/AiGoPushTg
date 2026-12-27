"""Separate activation from discovery and bind learning to the approved scope."""

from alembic import op

revision = "0002_operator_controls"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The legacy bootstrap may have created missing tables from current metadata.
    op.execute("ALTER TABLE channel_bindings ADD COLUMN IF NOT EXISTS activated_at TIMESTAMPTZ")
    op.execute("ALTER TABLE channel_analyses ADD COLUMN IF NOT EXISTS publication_context VARCHAR(64)")
    # Never infer the original provider or publication mode from today's settings.
    op.execute(
        "UPDATE channel_analyses SET publication_status = 'needs_review', "
        "publication_error = 'Не сохранены настройки генерации. Автоотправка отменена.' "
        "WHERE publication_context IS NULL AND publication_status IN ('pending', 'approved')"
    )
    op.execute("ALTER TABLE accounts ADD COLUMN IF NOT EXISTS learning_chat_ids TEXT")
    for table in ("accounts", "channel_bindings"):
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS learning_agent_id INTEGER")
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS learning_agent_url VARCHAR(500)")
        # Old jobs have no approved provider or frozen selection. Keep the last saved summary.
        ends = ", learning_ends_at = NULL" if table == "accounts" else ""
        op.execute(
            f"UPDATE {table} SET learning_status = 'idle', learning_started_at = NULL{ends} "
            "WHERE learning_status IN ('training', 'stopping')"
        )
    op.execute(
        "UPDATE channel_bindings SET activated_at = now() "
        "WHERE enabled AND reply_enabled AND activated_at IS NULL"
    )
    op.execute("UPDATE notification_outbox SET text = '', last_error = '' WHERE status = 'sent'")


def downgrade() -> None:
    op.drop_column("channel_analyses", "publication_context")
    for table in ("accounts", "channel_bindings"):
        op.drop_column(table, "learning_agent_id")
        op.drop_column(table, "learning_agent_url")
    op.drop_column("accounts", "learning_chat_ids")
    op.drop_column("channel_bindings", "activated_at")
