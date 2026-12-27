"""Store counts grouped by UTC hour and decision dimensions."""

from alembic import op
import sqlalchemy as sa

revision = "0004_analytics"
down_revision = "0003_drafts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "decision_hours",
        sa.Column("hour", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("account_id", sa.Integer, primary_key=True),
        sa.Column("agent_id", sa.Integer, primary_key=True),
        sa.Column("chat_id", sa.BigInteger, primary_key=True),
        sa.Column("route", sa.String(32), primary_key=True),
        sa.Column("reason", sa.String(48), primary_key=True),
        sa.Column("amount", sa.BigInteger, nullable=False),
        if_not_exists=True,
    )


def downgrade():
    op.drop_table("decision_hours")
