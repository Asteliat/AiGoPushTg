"""Authorize through a trusted terminal or a QR scan and install a fresh session."""

from __future__ import annotations

import argparse
import asyncio
import re
import secrets
from collections.abc import Awaitable, Callable
from getpass import getpass
from pathlib import Path

from sqlalchemy import case
from sqlalchemy.dialects.postgresql import insert
from telethon import TelegramClient

from app.settings import get_settings
from app.storage.db import SessionFactory, engine
from app.storage.models import Account
from app.telegram_gateway.proxy import encrypt_proxy, telethon_proxy
from app.telegram_gateway.session import configure_telethon_sqlite_session


async def save_authorized_account(me, session_path: Path, encrypted_proxy: str | None) -> Account:
    """Replace credentials atomically. Only new accounts receive automation defaults."""
    name = " ".join(x for x in (me.first_name, me.last_name) if x) or str(me.id)
    stmt = insert(Account).values(
        telegram_user_id=me.id,
        username=me.username,
        display_name=name[:160],
        session_path=str(session_path),
        proxy_config_encrypted=encrypted_proxy,
        enabled=True,
        connection_status="connecting",
        reply_mode="manual",
        ai_enabled=False,
    )
    changes = {
        "username": stmt.excluded.username,
        "display_name": stmt.excluded.display_name,
        "session_path": stmt.excluded.session_path,
        "connection_status": case(
            (Account.enabled.is_(False), "disconnected"),
            (Account.manual_pause.is_(True), "paused"),
            else_="connecting",
        ),
    }
    # A direct login must not silently remove an existing worker proxy.
    if encrypted_proxy is not None:
        changes["proxy_config_encrypted"] = stmt.excluded.proxy_config_encrypted
    stmt = stmt.on_conflict_do_update(
        index_elements=[Account.telegram_user_id], set_=changes
    ).returning(Account)
    async with SessionFactory() as db:
        account = await db.scalar(stmt)
        await db.commit()
        return account


def enrollment_summary(account: Account) -> str:
    if not account.enabled:
        status = "аккаунт выключен"
    elif account.manual_pause:
        status = "аккаунт на паузе"
    else:
        status = "аккаунт включён"
    ai = "включён" if account.ai_enabled else "выключен"
    mode = "автоматический" if account.reply_mode == "automatic" else "ручной"
    proxy = "настроен" if account.proxy_config_encrypted else "отключён"
    return (
        f"Сессия «{account.display_name}» сохранена, {status}.\n"
        f"ИИ аккаунта {ai}. Режим ответов в чатах — {mode}. Прокси {proxy}."
    )


async def authorize_account(
    authenticate: Callable[[TelegramClient], Awaitable[None]],
    proxy_config: dict | None = None,
) -> Account:
    """Never open a session owned by a worker, even during repeated login."""
    cfg = get_settings()
    if not cfg.telegram_api_id or not cfg.telegram_api_hash:
        raise ValueError("Заполните TELEGRAM_API_ID и TELEGRAM_API_HASH в .env")
    encrypted = encrypt_proxy(proxy_config)
    folder = cfg.data_dir / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    path = folder / ("account_" + secrets.token_hex(16))
    save: asyncio.Task[Account] | None = None
    try:
        client = TelegramClient(
            str(path),
            cfg.telegram_api_id,
            cfg.telegram_api_hash,
            proxy=telethon_proxy(config=proxy_config),
        )
        try:
            configure_telethon_sqlite_session(client)
            await authenticate(client)
            me = await client.get_me()
            if me is None:
                raise RuntimeError("Telegram не вернул профиль.")
        finally:
            await client.disconnect()
        path.with_suffix(".session").chmod(0o600)
        # Once the database can reference the session, cancellation must not
        # unlink its file midway through the commit.
        save = asyncio.create_task(save_authorized_account(me, path, encrypted))
        try:
            return await asyncio.shield(save)
        except asyncio.CancelledError:
            await save
            raise
    finally:
        if save is None or save.cancelled() or (save.done() and save.exception() is not None):
            for suffix in (".session", ".session-journal", ".session-wal", ".session-shm"):
                path.with_suffix(suffix).unlink(missing_ok=True)


def _prompt_proxy() -> dict:
    kind = input("Тип прокси (socks5/http): ").strip().lower()
    host = input("Адрес прокси: ").strip()
    port = input("Порт прокси: ").strip()
    username = input("Логин прокси (оставьте пустым без авторизации): ").strip()
    password = getpass("Пароль прокси: ") if username else ""
    return {"type": kind, "host": host, "port": port, "username": username, "password": password}


async def main(*, use_proxy: bool = False) -> None:
    phone = input("Номер телефона вашего Telegram-аккаунта: ").strip()
    if not re.fullmatch(r"\+?[0-9]{7,16}", phone):
        raise SystemExit("Некорректный номер.")

    async def terminal_login(client: TelegramClient) -> None:
        # Telethon runs its interactive prompts only in this terminal.
        await client.start(phone=phone)

    account = await authorize_account(terminal_login, _prompt_proxy() if use_proxy else None)
    print(enrollment_summary(account))
    print("Не копируйте session-файл в Git или чаты.")


if __name__ == "__main__":
    from app.storage.migrate import upgrade_database

    parser = argparse.ArgumentParser(description="Подключение аккаунта Telegram в терминале")
    parser.add_argument("--proxy", action="store_true", help="Запросить параметры SOCKS5 или HTTP")
    args = parser.parse_args()

    async def run() -> None:
        try:
            await upgrade_database()
            await main(use_proxy=args.proxy)
        finally:
            await engine.dispose()

    asyncio.run(run())
