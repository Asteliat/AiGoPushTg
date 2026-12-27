"""Operator draft inbox and worker queue."""

from alembic import op

from app.storage.models import ReplyDraft

revision = "0003_drafts"
down_revision = "0002_operator_controls"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Legacy installations may have bootstrapped this table from current metadata.
    ReplyDraft.__table__.create(op.get_bind(), checkfirst=True)


def downgrade() -> None:
    ReplyDraft.__table__.drop(op.get_bind(), checkfirst=True)
