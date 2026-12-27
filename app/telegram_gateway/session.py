"""SQLite settings for Telethon session databases shared with snapshot readers."""

import logging
import sqlite3
import time
from pathlib import Path

logger = logging.getLogger(__name__)

SESSION_BUSY_TIMEOUT_MS = 30_000


def configure_telethon_sqlite_session(client) -> bool:
    """Enable WAL and a bounded busy timeout on a Telethon SQLite session.

    The worker owns the live session while the control bot may create a consistent
    SQLite backup for read/search operations. WAL lets that backup read without
    blocking Telethon's entity-cache writes.
    """
    session = getattr(client, "session", None)
    connection = getattr(session, "_conn", None)
    if connection is None:
        logger.warning("Telethon session has no SQLite connection; WAL was not configured")
        return False

    try:
        connection.execute(f"PRAGMA busy_timeout = {SESSION_BUSY_TIMEOUT_MS}")
        row = connection.execute("PRAGMA journal_mode = WAL").fetchone()
        mode = str(row[0]).lower() if row else ""
        connection.execute("PRAGMA synchronous = NORMAL")
        if mode != "wal":
            logger.warning("Could not enable WAL for Telethon session (journal_mode=%s)", mode or "unknown")
            return False
        logger.info("Telethon session SQLite configured: journal_mode=WAL busy_timeout=%sms", SESSION_BUSY_TIMEOUT_MS)
        return True
    except Exception:
        logger.exception("Could not configure Telethon session SQLite")
        return False


def copy_sqlite_session(source_path: str, snapshot_path: str) -> None:
    """Create and integrity-check a private SQLite session snapshot with bounded busy retries."""
    last_error: Exception | None = None
    for attempt in range(5):
        source_db = None
        snapshot_db = None
        try:
            source_uri = Path(source_path).resolve(strict=True).as_uri() + "?mode=ro"
            source_db = sqlite3.connect(source_uri, uri=True, timeout=30)
            snapshot_db = sqlite3.connect(snapshot_path, timeout=30)
            source_db.execute("PRAGMA busy_timeout = 30000")
            snapshot_db.execute("PRAGMA busy_timeout = 30000")
            deadline = time.monotonic() + SESSION_BUSY_TIMEOUT_MS / 1000

            def check_progress(status, remaining, total):
                if status in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} and time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for a SQLite session snapshot")

            source_db.backup(snapshot_db, pages=128, sleep=0.05, progress=check_progress)
            check = snapshot_db.execute("PRAGMA quick_check").fetchone()
            if not check or check[0] != "ok":
                raise sqlite3.DatabaseError("SQLite snapshot integrity check failed.")
            return
        except sqlite3.OperationalError as exc:
            last_error = exc
            message = str(exc).lower()
            if attempt == 4 or not any(word in message for word in ("locked", "busy")):
                raise RuntimeError(f"Не удалось безопасно скопировать SQLite-сессию: {exc}") from exc
            time.sleep(min(0.25 * (2 ** attempt), 2.0))
        finally:
            if snapshot_db is not None:
                snapshot_db.close()
            if source_db is not None:
                source_db.close()
    if last_error is not None:
        raise RuntimeError(f"Не удалось создать снимок сессии: {last_error}") from last_error
