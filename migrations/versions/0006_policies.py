"""Account reply windows, policy snapshots and opted-in simulation suites."""

from alembic import op
from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    MetaData,
    String,
    Table,
    UniqueConstraint,
)

revision = "0006_policies"
down_revision = "0005_budgets"
branch_labels = None
depends_on = None


def _tables():
    metadata = MetaData()
    Table("accounts", metadata, Column("id", Integer, primary_key=True))

    def owner():
        return Column(
            "account_id", ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, index=True
        )

    return (
        Table(
            "account_policy_versions",
            metadata,
            Column("id", Integer, primary_key=True),
            owner(),
            Column("settings", JSON, nullable=False),
            Column("source", String(32), nullable=False),
            Column("created_at", DateTime(timezone=True), nullable=False),
        ),
        Table(
            "account_policy_templates",
            metadata,
            Column("id", Integer, primary_key=True),
            Column("name", String(60), nullable=False, unique=True),
            Column("settings", JSON, nullable=False),
        ),
        Table(
            "account_scenario_suites",
            metadata,
            Column("id", Integer, primary_key=True),
            owner(),
            Column("name", String(60), nullable=False),
            Column("case_count", Integer, nullable=False),
            Column("cases", JSON, nullable=False),
            UniqueConstraint("account_id", "name", name="uq_scenario_suite_name"),
        ),
    )


def upgrade():
    op.execute("ALTER TABLE accounts ADD COLUMN IF NOT EXISTS schedule JSON")
    op.execute(
        "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS policy_revision INTEGER NOT NULL DEFAULT 0"
    )
    for table in _tables():
        table.create(op.get_bind(), checkfirst=True)


def downgrade():
    for table in reversed(_tables()):
        table.drop(op.get_bind(), checkfirst=True)
    op.drop_column("accounts", "policy_revision")
    op.drop_column("accounts", "schedule")
