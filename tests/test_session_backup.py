import io
import os
import sqlite3
import sys
import tarfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.fernet import Fernet

from app.storage import session_backup as backup


@pytest.fixture
def source(tmp_path):
    directory = tmp_path / "data" / "sessions"
    directory.mkdir(parents=True)
    path = directory / "account_1.session"
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE state (message TEXT)")
        writer.execute("INSERT INTO state VALUES ('committed to WAL')")
        writer.commit()
        assert Path(str(path) + "-wal").stat().st_size > 0
        yield path


def _create(path, *, key=""):
    data = path.parent.parent
    return backup.create_backup(
        [str(path), str(path.with_suffix(""))], data, data.parent / "backups", key=key
    )


@pytest.mark.parametrize("encrypted", [False, True])
def test_roundtrip_of_live_wal_only_includes_registered_files(
    source, tmp_path, caplog, encrypted, monkeypatch
):
    (source.parent / "orphan.session").write_bytes(b"not registered")
    key = Fernet.generate_key().decode() if encrypted else ""
    archive = _create(source, key=key)
    assert archive.name.endswith(".tar.gz.fernet" if key else ".tar.gz")
    assert ("unencrypted" in caplog.text) == (not encrypted)
    assert list(archive.parent.iterdir()) == [archive]
    if key:
        with pytest.raises(ValueError, match="SESSION_BACKUP_KEY"):
            backup.restore_backup(archive, tmp_path / "bad", key=Fernet.generate_key())
        assert not list((tmp_path / "bad").iterdir())
        with pytest.raises(ValueError, match="SESSION_BACKUP_KEY"):
            backup.restore_backup(archive, tmp_path / "bad")

    restore = tmp_path / "restore"
    monkeypatch.setenv("SESSION_BACKUP_KEY", key)
    monkeypatch.setattr(sys, "argv", ["session_backup", "restore", str(archive), str(restore)])
    backup.main()
    restored = restore / "sessions" / source.name
    assert list(restored.parent.iterdir()) == [restored]
    if os.name == "posix":
        assert archive.stat().st_mode & 0o777 == 0o600
        assert restored.stat().st_mode & 0o777 == 0o600
    with closing(sqlite3.connect(restored)) as db:
        assert db.execute("SELECT message FROM state").fetchone() == ("committed to WAL",)
    with pytest.raises(ValueError, match="empty directory"):
        backup.restore_backup(archive, restore, key=key)


def test_partial_backup_is_never_published_or_rotated(source, tmp_path, monkeypatch):
    directory = tmp_path / "backups"
    directory.mkdir()
    old = directory / "sessions-20000101-010203.tar.gz"
    old.write_bytes(b"previous")
    os.utime(old, (10, 10))
    monkeypatch.setattr(backup, "MAX_ENCRYPTED_INPUT", 1)
    with pytest.raises(ValueError, match="limit"):
        _create(source, key=Fernet.generate_key())
    assert list(directory.iterdir()) == [old]
    assert old.read_bytes() == b"previous"


def test_retention_only_touches_expired_session_archives(source, tmp_path):
    directory = tmp_path / "backups"
    directory.mkdir()
    stale = directory / "sessions-20200101-000000-012345.tar.gz.fernet"
    legacy = directory / "sessions-20200101-000000.tar.gz"
    recent = directory / "sessions-20200202-222222.tar.gz"
    unrelated = directory / "sessions-custom.tar.gz"
    age = (datetime.now(timezone.utc) - timedelta(days=15)).timestamp()
    for path in (stale, legacy, unrelated, recent):
        path.touch()
        if path != recent:
            os.utime(path, (age, age))
    current = _create(source)
    assert set(directory.iterdir()) == {recent, current, unrelated}


def test_external_or_missing_session_aborts_without_archive(source, tmp_path):
    outside = tmp_path / "other.session"
    outside.write_bytes(b"external")
    for path in (outside, source.parent / "missing.session"):
        with pytest.raises(ValueError, match="missing or outside"):
            backup.create_backup([str(path)], source.parent.parent, tmp_path / "backups")
    assert not (tmp_path / "backups").exists()


def test_restore_rejects_truncated_gzip_before_publication(source, tmp_path):
    archive = _create(source)
    archive.write_bytes(archive.read_bytes()[:-4])
    with pytest.raises(EOFError):
        backup.restore_backup(archive, tmp_path / "restore")
    assert not list((tmp_path / "restore").iterdir())


@pytest.mark.parametrize(
    "member_name,kind",
    [
        ("sessions/../../escape.session", tarfile.REGTYPE),
        ("sessions/link.session", tarfile.SYMTYPE),
        ("sessions/link.session", tarfile.LNKTYPE),
        ("sessions/file.txt", tarfile.REGTYPE),
    ],
)
def test_restore_refuses_unsafe_members_without_publishing(tmp_path, member_name, kind):
    archive = tmp_path / "bad.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        member = tarfile.TarInfo(member_name)
        member.size, member.type = 128, kind
        tar.addfile(member, io.BytesIO(b"x" * 128))
    with pytest.raises(ValueError, match="Unsupported member"):
        backup.restore_backup(archive, tmp_path / "restore")
    assert list((tmp_path / "restore").iterdir()) == []


def test_closed_wal_readonly_mount_fallback(tmp_path, monkeypatch):
    directory = tmp_path / "data" / "sessions"
    directory.mkdir(parents=True)
    path = directory / "closed.session"
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE state (message TEXT)")
        db.commit()
    real_copy = backup.copy_sqlite_session

    def readonly(source, snapshot):
        if Path(source) == path:
            cause = sqlite3.OperationalError("attempt to write a readonly database")
            cause.sqlite_errorcode = sqlite3.SQLITE_READONLY
            raise RuntimeError("SQLite error") from cause
        real_copy(source, snapshot)

    monkeypatch.setattr(backup, "copy_sqlite_session", readonly)
    restored = backup.restore_backup(_create(path), tmp_path / "restore")
    assert (restored / path.name).exists()


async def test_registered_query_includes_disabled_accounts(monkeypatch):
    from app.storage import db

    fake_session = SimpleNamespace(scalars=AsyncMock(return_value=["a", "b"]))
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = fake_session
    monkeypatch.setattr(db, "SessionFactory", factory)
    monkeypatch.setattr(db, "engine", SimpleNamespace(dispose=AsyncMock()))
    assert await backup.registered_session_paths() == ["a", "b"]
    query = str(fake_session.scalars.await_args.args[0]).lower()
    assert "accounts.session_path" in query
    assert "enabled" not in query and "manual_pause" not in query
