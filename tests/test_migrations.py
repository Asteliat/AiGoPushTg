"""Migrations: path selection, revision history and the indexes the runtime relies on."""

from alembic.script import ScriptDirectory

from app.storage import models  # noqa: F401  (importing registers every table)
from app.storage.db import Base
from app.storage.migrate import _alembic_config, decide_path


def test_empty_database_is_created_by_alembic() -> None:
    assert decide_path(has_alembic_version=False, has_app_tables=False) == "alembic"


def test_migrated_database_is_upgraded_by_alembic() -> None:
    assert decide_path(has_alembic_version=True, has_app_tables=True) == "alembic"


def test_pre_alembic_database_uses_the_legacy_bridge_once() -> None:
    assert decide_path(has_alembic_version=False, has_app_tables=True) == "legacy"


def test_migration_history_has_a_single_head() -> None:
    script = ScriptDirectory.from_config(_alembic_config())
    assert len(script.get_heads()) == 1
    revisions = [rev.revision for rev in script.walk_revisions()]
    assert revisions[-2:] == ["0002_operator_controls", "0001_baseline"]


def test_models_declare_the_indexes_the_runtime_relies_on() -> None:
    indexes = {index.name for table in Base.metadata.tables.values() for index in table.indexes}
    assert {
        "ix_chat_bindings_account_enabled",
        "ix_channel_bindings_account_enabled",
        "ix_channel_bindings_learning",
        "ix_channel_analyses_account_created",
        "ix_channel_post_states_due",
        "ix_notification_outbox_due",
        "ix_automation_recipients_task_id",
    } <= indexes
