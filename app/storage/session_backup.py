"""Back up only registered Telegram SQLite sessions, or restore to an empty directory."""

from __future__ import annotations

import argparse
import asyncio
import gzip
import io
import logging
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
from collections.abc import Iterable
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from app.telegram_gateway.session import copy_sqlite_session

logger = logging.getLogger(__name__)
MAX_ENCRYPTED_INPUT = 64 * 1024 * 1024  # Fernet authenticates a complete buffer in RAM.
RETENTION = timedelta(days=14)
_ARCHIVE_NAME = re.compile(r"sessions-\d{8}-\d{6}(?:-\d{6})?\.tar\.gz(?:\.fernet)?")
_SESSION_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.session")


async def registered_session_paths() -> list[str]:
    # Restoration must work before PostgreSQL is available.
    from sqlalchemy import select

    from app.storage.db import SessionFactory, engine
    from app.storage.models import Account

    try:
        async with SessionFactory() as db:
            return list(await db.scalars(select(Account.session_path).distinct()))
    finally:
        await engine.dispose()


def _session_file(data_dir: Path, stored: str) -> Path:
    directory = data_dir / "sessions"
    source = Path(stored if stored.endswith(".session") else stored + ".session")
    if (
        directory.is_symlink()
        or source.parent.resolve() != directory.resolve()
        or not _SESSION_NAME.fullmatch(source.name)
        or not source.is_file()
        or any(Path(str(source) + tail).is_symlink() for tail in ("", "-wal", "-shm", "-journal"))
    ):
        raise ValueError("A registered session is missing or outside the sessions directory")
    return source.resolve(strict=True)


def _snapshot(source: Path, target: Path) -> None:
    """Use SQLite's online backup API for live writers, including uncheckpointed WAL."""
    before = source.stat()
    try:
        copy_sqlite_session(str(source), str(target))
    except RuntimeError as exc:
        # A closed WAL database on a read-only mount may have no -shm/-wal.
        # SQLite then cannot create the sidecars. Stage only a stable, closed
        # database on private writable storage and still validate it via SQLite.
        cause = exc.__cause__
        if not isinstance(cause, sqlite3.OperationalError) or (
            getattr(cause, "sqlite_errorcode", 0) & 0xFF
        ) not in {sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN}:
            raise

        def closed_and_unchanged() -> bool:
            now = source.stat()
            return (
                now.st_ino == before.st_ino
                and now.st_size == before.st_size
                and now.st_mtime_ns == before.st_mtime_ns
                and not any(
                    Path(str(source) + tail).exists() for tail in ("-wal", "-shm", "-journal")
                )
            )

        if not closed_and_unchanged():
            raise
        with tempfile.TemporaryDirectory() as folder:
            staged = Path(folder) / "closed.session"
            shutil.copyfile(source, staged)
            if not closed_and_unchanged():
                raise
            copy_sqlite_session(str(staged), str(target))
    target.chmod(0o600)


def _rotate(directory: Path, now: datetime) -> None:
    cutoff = (now - RETENTION).timestamp()
    for path in directory.iterdir():
        if (
            _ARCHIVE_NAME.fullmatch(path.name)
            and not path.is_symlink()
            and path.is_file()
            and path.stat().st_mtime < cutoff
        ):
            path.unlink()


def create_backup(
    paths: Iterable[str], data_dir: Path, backup_dir: Path, *, key: str | bytes = ""
) -> Path:
    cipher = Fernet(key) if key else None
    if cipher is None:
        logger.warning("SESSION_BACKUP_KEY is empty. Telegram session backup is unencrypted.")
    sources = sorted({_session_file(data_dir, value) for value in paths})
    now = datetime.now(timezone.utc)
    name = f"sessions-{now:%Y%m%d-%H%M%S-%f}.tar.gz" + (".fernet" if cipher else "")
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination = backup_dir / name
    # Plaintext snapshots never enter the backup volume when encryption is enabled.
    with tempfile.TemporaryDirectory() as work, tempfile.TemporaryFile() as archive:
        with tarfile.open(fileobj=archive, mode="w:gz") as tar:
            for source in sources:
                snapshot = Path(work) / source.name
                _snapshot(source, snapshot)
                tar.add(snapshot, arcname=f"sessions/{source.name}", recursive=False)
                snapshot.unlink()
        if cipher and archive.tell() > MAX_ENCRYPTED_INPUT:
            raise ValueError("Compressed session backup exceeds the 64 MiB Fernet limit")
        archive.seek(0)
        with tempfile.TemporaryDirectory(dir=backup_dir) as publish:
            pending = Path(publish) / "archive.tmp"
            with pending.open("xb") as out:
                pending.chmod(0o600)
                if cipher:
                    out.write(cipher.encrypt(archive.read()))
                else:
                    shutil.copyfileobj(archive, out)
                out.flush()
                os.fsync(out.fileno())
            pending.replace(destination)
    _rotate(backup_dir, now)
    return destination


@contextmanager
def _read_archive(path: Path, key: str | bytes):
    with path.open("rb") as stream:
        if path.suffix != ".fernet":
            yield stream
            return
        if not key:
            raise ValueError("SESSION_BACKUP_KEY is required for encrypted archives")
        # Include the Fernet header, padding, MAC and base64 expansion.
        limit = ((MAX_ENCRYPTED_INPUT + 128) // 3 + 1) * 4
        token = stream.read(limit + 1)
        if len(token) > limit:
            raise ValueError("Encrypted session backup exceeds the Fernet size limit")
        try:
            decrypted = Fernet(key).decrypt(token)
        except InvalidToken as exc:
            raise ValueError("Incorrect SESSION_BACKUP_KEY or invalid encrypted archive") from exc
        if len(decrypted) > MAX_ENCRYPTED_INPUT:
            raise ValueError("Compressed session backup exceeds the 64 MiB Fernet limit")
        with io.BytesIO(decrypted) as buffer:
            yield buffer


def restore_backup(archive: Path, destination: Path, *, key: str | bytes = "") -> Path:
    """Stage regular SQLite files in private storage and publish only a complete restore."""
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    if destination.is_symlink() or any(destination.iterdir()):
        raise ValueError("Restore destination must be an empty directory")
    result = destination / "sessions"
    with tempfile.TemporaryDirectory(dir=destination) as work:
        staging = Path(work) / "sessions"
        staging.mkdir(mode=0o700)
        with (
            _read_archive(archive, key) as stream,
            gzip.GzipFile(fileobj=stream, mode="rb") as compressed,
            tarfile.open(fileobj=compressed, mode="r|") as tar,
        ):
            for member in tar:
                name = member.name.removeprefix("sessions/")
                if (
                    not member.isfile()
                    or not member.name.startswith("sessions/")
                    or not _SESSION_NAME.fullmatch(name)
                    or member.size < 100
                    or member.size > shutil.disk_usage(staging).free
                ):
                    raise ValueError("Unsupported member in session archive")
                path = staging / name
                with tar.extractfile(member) as src, path.open("xb") as out:
                    path.chmod(0o600)
                    shutil.copyfileobj(src, out)
                uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
                with closing(sqlite3.connect(uri, uri=True)) as db:
                    if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                        raise ValueError("Restored SQLite snapshot failed integrity check")
            # Tar can stop at its end marker before gzip sees the trailer.
            # Force gzip to verify the checksum and reject truncated archives.
            while compressed.read(65536):
                pass
        staging.rename(result)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action")
    restore = commands.add_parser("restore", help="Restore into an empty directory")
    restore.add_argument("archive", type=Path)
    restore.add_argument("destination", type=Path)
    args = parser.parse_args()
    key = os.environ.get("SESSION_BACKUP_KEY", "").strip()
    if args.action == "restore":
        print(restore_backup(args.archive, args.destination, key=key))
    else:
        from app.settings import get_settings
        from app.services.operations import mark_session_backup

        print(
            create_backup(
                asyncio.run(registered_session_paths()),
                get_settings().data_dir,
                Path("/backups"),
                key=key,
            )
        )

        asyncio.run(mark_session_backup())


if __name__ == "__main__":
    main()
