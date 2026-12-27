"""Database migrations.

New and already migrated databases are upgraded by Alembic. A database created before
Alembic existed is brought up to date once by the legacy bridge and then marked as
migrated, so every later schema change is a normal revision.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from app.settings import get_settings
from app.storage.db import engine

_ROOT = Path(__file__).resolve().parents[2]
# Any one of these means the database was created by the application, not by Alembic.
_APP_TABLES = ("accounts", "app_settings", "ai_agents", "chat_bindings")

_logger = logging.getLogger(__name__)


def decide_path(*, has_alembic_version: bool, has_app_tables: bool) -> str:
    """Return "legacy" for a pre-Alembic database and "alembic" for anything else."""
    if has_app_tables and not has_alembic_version:
        return "legacy"
    return "alembic"


def _alembic_config() -> Config:
    config = Config(str(_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(_ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", get_settings().database_url.replace("%", "%%"))
    return config


async def _probe() -> tuple[bool, bool]:
    async with engine.connect() as connection:
        has_alembic_version = bool(
            (await connection.execute(text("SELECT to_regclass('public.alembic_version')"))).scalar()
        )
        has_app_tables = False
        for table in _APP_TABLES:
            found = (await connection.execute(text(f"SELECT to_regclass('public.{table}')"))).scalar()
            if found:
                has_app_tables = True
                break
    return has_alembic_version, has_app_tables


async def upgrade_database() -> str:
    """Bring the database up to date and return the path that was taken."""
    has_alembic_version, has_app_tables = await _probe()
    path = decide_path(has_alembic_version=has_alembic_version, has_app_tables=has_app_tables)
    config = _alembic_config()
    if path == "legacy":
        from app.storage.legacy import bootstrap_legacy_schema

        await bootstrap_legacy_schema()
        # Alembic drives its own engine, so it must not run inside this event loop.
        await asyncio.to_thread(command.stamp, config, "0001_baseline")
        await asyncio.to_thread(command.upgrade, config, "head")
        _logger.info("Legacy database upgraded and marked as migrated.")
    else:
        await asyncio.to_thread(command.upgrade, config, "head")
        _logger.info("Database schema is up to date.")
    await engine.dispose()
    return path


async def main() -> None:
    cfg = get_settings()
    cfg.validate_production("migrate")
    logging.basicConfig(level=cfg.log_level.upper())
    await upgrade_database()


if __name__ == "__main__":
    asyncio.run(main())
