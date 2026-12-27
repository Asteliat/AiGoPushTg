"""Account connection by QR scan or through a trusted terminal."""

from __future__ import annotations

import asyncio
import io
import logging

import qrcode
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, Message
from telethon.errors import SessionPasswordNeededError

from app.bot.core import (
    CANCEL,
    LOGIN_TASKS,
    MAIN,
    Flow,
    cfg,
    check_cb,
    check_msg,
    delete_msg,
    edit,
    edit_anchor,
    finish_prompt,
    kb,
    private,
    prompt_message,
    router,
)
from app.bot.navigation import cancel_return_for
from app.storage.db import SessionFactory
from app.storage.models import Account
from app.telegram_gateway.enroll import authorize_account, enrollment_summary
from app.telegram_gateway.proxy import ProxyConfigurationError, encrypt_proxy

TERMINAL_INSTRUCTIONS = (
    "Вход по номеру или с двухэтапной проверкой доступен в доверенном терминале сервера.\n"
    "Запустите из папки проекта\n\n"
    "docker compose run --rm bot python -m app.telegram_gateway.enroll\n\n"
    "Для входа через прокси добавьте --proxy в конец команды. "
    "Никому не пересылайте код входа и пароль Telegram. Не вводите их в боте."
)


@router.callback_query(F.data == "acc:add")
async def acc_add(c, state: FSMContext):
    if not await check_cb(c):
        return
    if not cfg.telegram_api_id or not cfg.telegram_api_hash:
        await c.answer("Заполните TELEGRAM_API_ID и TELEGRAM_API_HASH в .env.", show_alert=True)
        return
    await state.clear()
    await edit(
        c,
        "➕ Добавить аккаунт\n\nВыберите способ входа. Для аккаунта с паролем Telegram "
        "используйте терминал. Повторный вход сохраняет настройки ИИ и паузу.",
        kb(
            [
                [("📷 QR · без прокси", "acc:add:direct")],
                [("🌐 QR · через прокси", "acc:add:proxy")],
                [("💻 Телефон и 2FA · терминал", "acc:add:terminal")],
            ]
        ),
    )


@router.callback_query(
    F.data.in_({"acc:add:terminal", "acc:add:phone:direct", "acc:add:phone:proxy"})
)
async def terminal_instructions(c: CallbackQuery, state: FSMContext):
    """Old phone buttons are read-only and can never initiate a code prompt."""
    if not await check_cb(c):
        return
    await state.clear()
    await edit(c, TERMINAL_INSTRUCTIONS, kb([[("👤 Открыть аккаунты", "acc:list")]]))


async def start_qr_login(bot, uid, state: FSMContext, proxy_config=None):
    if uid in LOGIN_TASKS and not LOGIN_TASKS[uid].done():
        await bot.send_message(uid, "Вход уже запущен. Отмените текущий процесс перед новым.")
        return
    ui_data = await state.get_data()
    await state.clear()
    await state.update_data(return_callback="acc:add")
    if not await edit_anchor(bot, ui_data, "Готовлю QR-вход…", CANCEL):
        await bot.send_message(uid, "Готовлю QR-вход…", reply_markup=CANCEL)
    LOGIN_TASKS[uid] = asyncio.create_task(qr_login(bot, uid, proxy_config, ui_data))


@router.callback_query(F.data.in_({"acc:add:direct", "acc:add:proxy"}))
async def acc_add_qr(c, state: FSMContext):
    if not await check_cb(c):
        return
    if not cfg.telegram_api_id or not cfg.telegram_api_hash:
        await c.answer("Заполните TELEGRAM_API_ID и TELEGRAM_API_HASH в .env.", show_alert=True)
        return
    with_proxy = c.data == "acc:add:proxy"
    if with_proxy and not cfg.proxy_encryption_key.strip():
        await c.answer(
            "Сначала задайте PROXY_ENCRYPTION_KEY в .env и перезапустите приложение.",
            show_alert=True,
        )
        return
    await state.clear()
    await state.update_data(
        ui_chat_id=c.message.chat.id,
        ui_message_id=c.message.message_id,
        return_callback=cancel_return_for(c.data),
    )
    if not with_proxy:
        await c.answer()
        await start_qr_login(c.message.bot, c.from_user.id, state)
        return
    await edit(
        c,
        "Выберите тип прокси.",
        kb(
            [
                [("SOCKS5", "proxy:type:socks5"), ("HTTP", "proxy:type:http")],
                [("❌ Отмена", "nav:cancel")],
            ]
        ),
    )


@router.callback_query(F.data.startswith("proxy:type:"))
async def proxy_type(c, state: FSMContext):
    if not await check_cb(c):
        return
    kind = c.data.rsplit(":", 1)[-1]
    if kind not in {"socks5", "http"}:
        await c.answer("Неизвестный тип прокси.", show_alert=True)
        return
    existing = await state.get_data()
    if (existing.get("ui_chat_id"), existing.get("ui_message_id")) != (
        c.message.chat.id,
        c.message.message_id,
    ):
        await c.answer("Этот выбор прокси устарел. Откройте настройки заново.", show_alert=True)
        return
    await state.update_data(
        proxy_type=kind,
        ui_chat_id=c.message.chat.id,
        ui_message_id=c.message.message_id,
        return_callback=existing.get("return_callback", "acc:list"),
    )
    await state.set_state(Flow.proxy_host)
    await edit(c, "Введите IP-адрес или домен прокси:", CANCEL)


@router.message(Flow.proxy_host)
async def proxy_host(m: Message, state: FSMContext):
    if not await check_msg(m) or not await private(m):
        return
    host = (m.text or "").strip()
    if (
        not host
        or len(host) > 253
        or any(ch.isspace() for ch in host)
        or "://" in host
        or "/" in host
    ):
        await prompt_message(m, state, "Введите только IP или домен, без протокола и пути.")
        return
    await delete_msg(m)
    await state.update_data(proxy_host=host)
    await state.set_state(Flow.proxy_port)
    await prompt_message(m, state, "Введите порт прокси (1–65535):")


@router.message(Flow.proxy_port)
async def proxy_port(m: Message, state: FSMContext):
    if not await check_msg(m) or not await private(m):
        return
    value = (m.text or "").strip()
    if not value.isdigit() or not 1 <= int(value) <= 65535:
        await prompt_message(m, state, "Порт должен быть числом от 1 до 65535.")
        return
    await delete_msg(m)
    await state.update_data(proxy_port=int(value))
    await state.set_state(Flow.proxy_username)
    await prompt_message(m, state, "Логин прокси или «-», если авторизация не нужна:")


@router.message(Flow.proxy_username)
async def proxy_username(m: Message, state: FSMContext):
    if not await check_msg(m) or not await private(m):
        return
    value = (m.text or "").strip()
    await delete_msg(m)
    if value == "-":
        data = await state.get_data()
        config = {
            "type": data["proxy_type"],
            "host": data["proxy_host"],
            "port": data["proxy_port"],
            "username": "",
            "password": "",
        }
        if data.get("proxy_account_id"):
            await save_account_proxy(m, state, config)
        else:
            await start_qr_login(m.bot, m.from_user.id, state, config)
        return
    if not value or len(value) > 255:
        await prompt_message(m, state, "Логин должен быть от 1 до 255 символов или «-».")
        return
    await state.update_data(proxy_username=value)
    await state.set_state(Flow.proxy_password)
    await prompt_message(m, state, "Введите пароль прокси. Сообщение будет удалено по возможности:")


@router.message(Flow.proxy_password)
async def proxy_password(m: Message, state: FSMContext):
    if not await check_msg(m) or not await private(m):
        return
    password = (m.text or "").strip()
    await delete_msg(m)
    if not password or len(password) > 255:
        await prompt_message(m, state, "Пароль должен быть от 1 до 255 символов.")
        return
    data = await state.get_data()
    config = {
        "type": data["proxy_type"],
        "host": data["proxy_host"],
        "port": data["proxy_port"],
        "username": data["proxy_username"],
        "password": password,
    }
    if data.get("proxy_account_id"):
        await save_account_proxy(m, state, config)
    else:
        await start_qr_login(m.bot, m.from_user.id, state, config)


async def save_account_proxy(m: Message, state: FSMContext, config: dict):
    data = await state.get_data()
    aid = data.get("proxy_account_id")
    try:
        encrypted = encrypt_proxy(config)
    except ProxyConfigurationError as exc:
        await prompt_message(m, state, str(exc))
        return
    async with SessionFactory() as db:
        account = await db.get(Account, aid)
        if not account:
            await finish_prompt(m, state, "Аккаунт не найден.")
            return
        account.proxy_config_encrypted = encrypted
        account.connection_status = (
            "paused"
            if account.manual_pause
            else ("connecting" if account.enabled else "disconnected")
        )
        await db.commit()
    await finish_prompt(
        m,
        state,
        "Прокси сохранён зашифрованно. Worker переподключит аккаунт автоматически.",
        kb(
            [
                [("🌐 Настройки прокси", f"acc:proxysettings:{aid}")],
            ]
        ),
    )


async def qr_login(bot, uid, proxy_config=None, ui_data=None):
    async def scan(client):
        await client.connect()
        qr = await client.qr_login()
        stream = io.BytesIO()
        qrcode.make(qr.url).save(stream, format="PNG")
        message = await bot.send_photo(
            uid,
            BufferedInputFile(stream.getvalue(), filename="telegram-login.png"),
            caption="Откройте Telegram → Настройки → Устройства → Подключить устройство. "
            "Отсканируйте QR-код и никому его не пересылайте.",
            protect_content=True,
        )
        try:
            await qr.wait(timeout=120)
        finally:
            try:
                await bot.delete_message(uid, message.message_id)
            except Exception:
                logging.warning("Could not remove the Telegram login QR message")

    try:
        try:
            account = await authorize_account(scan, proxy_config)
            text = enrollment_summary(account)
            keyboard = kb([[("👤 Открыть аккаунт", f"acc:view:{account.id}")]])
        except SessionPasswordNeededError:
            text = "QR-вход остановлен. " + TERMINAL_INSTRUCTIONS
            keyboard = kb([[("👤 Открыть аккаунты", "acc:list")]])
        except ProxyConfigurationError as exc:
            text, keyboard = str(exc), MAIN
        except TimeoutError:
            text, keyboard = "Срок действия QR-кода истёк. Запустите вход заново.", MAIN
        except Exception as exc:
            text, keyboard = f"Не удалось подключить аккаунт ({type(exc).__name__}).", MAIN
        if not await edit_anchor(bot, ui_data or {}, text, keyboard):
            await bot.send_message(uid, text, reply_markup=keyboard)
    finally:
        if LOGIN_TASKS.get(uid) is asyncio.current_task():
            LOGIN_TASKS.pop(uid, None)
