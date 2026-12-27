"""Settings hub, verification mode, FloodWait policy and logs."""

from __future__ import annotations

from app.bot.core import CANCEL
from app.bot.core import Flow
from app.bot.core import cfg
from app.bot.core import check_cb
from app.bot.core import check_msg
from app.bot.core import delete_msg
from app.bot.core import edit
from app.bot.core import finish_prompt
from app.bot.core import get_join_floodwait_mode
from app.bot.core import kb
from app.bot.core import private
from app.bot.core import prompt_message
from app.bot.core import router
from app.bot.navigation import cancel_return_for
from app.services.captcha_client import CaptchaSolverClient
from app.services.captcha_settings import read_captcha_mode
from app.services.captcha_settings import write_captcha_mode
from app.services.challenge_monitor import ChallengeMode
from app.services.challenge_settings import read_challenge_mode
from app.services.challenge_settings import write_challenge_mode
from app.storage.db import SessionFactory
from app.services.notifications import cancel_destination
from app.storage.models import AppSetting
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery
from aiogram.types import Message

MODE_LABELS = {
    ChallengeMode.AUTO: "авто",
    ChallengeMode.NOTIFY: "уведомления",
    ChallengeMode.OFF: "выключены",
}
FLOODWAIT_LABELS = {"wait": "ждать", "stop": "остановить"}


def _mark(selected: bool) -> str:
    """The only marker a selected option gets."""
    return "✅ " if selected else ""


def _count(value: int, one: str, few: str, many: str) -> str:
    tail = value % 100
    if 11 <= tail <= 14:
        return many
    tail %= 10
    if tail == 1:
        return one
    if 2 <= tail <= 4:
        return few
    return many


def _mode_rows(prefix: str, mode: ChallengeMode):
    return [
        [(f"{_mark(mode is value)}{label}", f"{prefix}:{value.value}")]
        for value, label in (
            (ChallengeMode.AUTO, "Автоматически"),
            (ChallengeMode.NOTIFY, "Только уведомлять"),
            (ChallengeMode.OFF, "Выключить"),
        )
    ]


@router.callback_query(F.data == "nav:settings")
async def settings_cb(c: CallbackQuery):
    if not await check_cb(c):
        return
    captcha_mode = await read_captcha_mode()
    challenge_mode = await read_challenge_mode()
    floodwait_mode = await get_join_floodwait_mode()
    async with SessionFactory() as db:
        destinations = await _log_destinations(db)
    total = sum(len(items) for items in destinations.values())
    word = _count(total, "получатель", "получателя", "получателей")
    await edit(
        c,
        "⚙️ Настройки\n\n"
        "Эти настройки общие для всех аккаунтов. В карточке агента можно задать "
        "свои вероятности и паузы.\n\n"
        "Проверки — подтверждения в группах. Капчи — задачи с текстом или картинкой. "
        "FloodWait — пауза при ограничении Telegram.",
        kb(
            [
                [("🎚 Вероятности и паузы", "runtime:menu")],
                [(f"🛡 Проверки · {MODE_LABELS[challenge_mode]}", "challenge:settings")],
                [(f"🧩 Капчи · {MODE_LABELS[captcha_mode]}", "captcha:settings")],
                [(f"⏳ FloodWait · {FLOODWAIT_LABELS[floodwait_mode]}", "joinpolicy:menu")],
                [(f"🧾 Логи · {total} {word}", "logs:menu")],
            ]
        ),
    )


async def _solver_status() -> str:
    """One line about the captcha solver, so a broken setup is visible in the bot."""
    if not cfg.captcha_solver_url.strip():
        return "Сервис распознавания: не настроен."
    client = CaptchaSolverClient(url=cfg.captcha_solver_url, timeout=cfg.captcha_solver_timeout)
    health = await client.health()
    if health is None:
        return "Сервис распознавания недоступен."
    ocr = "модель картинок загружена" if health.get("ocr") else "без модели картинок"
    return f"Сервис распознавания: работает, {ocr}."


@router.callback_query(F.data == "captcha:settings")
async def captcha_settings(c: CallbackQuery):
    if not await check_cb(c):
        return
    mode = await read_captcha_mode()
    solver_line = await _solver_status()
    await edit(
        c,
        "🧩 Капчи\n\n"
        "Ответы на задачи, где нужно ввести число, слово из текста, код с картинки "
        "или нажать N-ю кнопку. Ответы даёт локальный сервис распознавания; если он "
        "не настроен или не уверен, капча уходит оператору. Капчи с личными данными "
        "не решаются никогда.\n\n"
        f"{solver_line}",
        kb(_mode_rows("captcha:set", mode)),
        screen="captcha:settings",
    )


@router.callback_query(F.data.startswith("captcha:set:"))
async def captcha_settings_save(c: CallbackQuery):
    if not await check_cb(c):
        return
    value = c.data.rsplit(":", 1)[-1]
    modes = {mode.value: mode for mode in ChallengeMode}
    if value not in modes:
        await c.answer("Неизвестное значение.", show_alert=True)
        return
    await write_captcha_mode(modes[value])
    await captcha_settings(c)


@router.callback_query(F.data == "challenge:settings")
async def challenge_settings(c: CallbackQuery):
    if not await check_cb(c):
        return
    mode = await read_challenge_mode()
    await edit(
        c,
        "🛡 Проверки Telegram\n\n"
        "В режиме «Автоматически» аккаунт сам проходит явные проверки в группах. "
        "Чужие проверки пропускаются.\n\n"
        "Если вашему аккаунту адресована кнопка «Я человек» или «Подтвердить» "
        "без пояснения, бот оставит решение за вами. В обоих включённых режимах "
        "уведомление придёт получателям из раздела «Логи → Основные логи».",
        kb(_mode_rows("challenge:set", mode)),
        screen="challenge:settings",
    )


@router.callback_query(F.data.startswith("challenge:set:"))
async def challenge_settings_save(c: CallbackQuery):
    if not await check_cb(c):
        return
    value = c.data.rsplit(":", 1)[-1]
    modes = {mode.value: mode for mode in ChallengeMode}
    if value not in modes:
        await c.answer("Неизвестное значение.", show_alert=True)
        return
    await write_challenge_mode(modes[value])
    await challenge_settings(c)


@router.callback_query(F.data == "joinpolicy:menu")
async def join_floodwait_settings(c: CallbackQuery):
    if not await check_cb(c):
        return
    mode = await get_join_floodwait_mode()
    await edit(
        c,
        "⏳ FloodWait при вступлении\n\n"
        "Telegram может задержать вступление в группу. Ждать — дождаться срока и "
        "повторить попытку. Остановить — прервать вступление и показать срок "
        "ограничения.\n\n"
        "Каждое вступление всё равно требует подтверждения.",
        kb(
            [
                [
                    (f"{_mark(mode == 'wait')}Ждать", "joinpolicy:set:wait"),
                    (f"{_mark(mode == 'stop')}Остановить", "joinpolicy:set:stop"),
                ]
            ]
        ),
        screen="joinpolicy:menu",
    )


@router.callback_query(F.data.startswith("joinpolicy:set:"))
async def join_floodwait_settings_save(c: CallbackQuery):
    if not await check_cb(c):
        return
    mode = c.data.rsplit(":", 1)[-1]
    if mode not in FLOODWAIT_LABELS:
        await c.answer("Неизвестный режим.", show_alert=True)
        return
    async with SessionFactory() as db:
        setting = await db.get(AppSetting, "join_floodwait_mode")
        if setting:
            setting.value = mode
        else:
            db.add(AppSetting(key="join_floodwait_mode", value=mode))
        await db.commit()
    await join_floodwait_settings(c)


LOG_CATEGORIES = {
    "main": "📌 Основные логи",
    "replies": "💬 Ответы ИИ",
    "errors": "🚨 Ошибки",
    "learning": "🧠 Обучение",
    "channels": "📡 Каналы и обсуждения",
}


def log_destinations_from_value(value: str | None) -> list[tuple[int, int | None]]:
    """Parse legacy chat IDs and chat_id:message_thread_id destinations."""
    result: list[tuple[int, int | None]] = []
    for raw in (value or "").replace(";", ",").split(","):
        parts = raw.strip().split(":")
        try:
            chat_id = int(parts[0])
            thread_id = int(parts[1]) if len(parts) == 2 else None
        except (TypeError, ValueError):
            continue
        if len(parts) > 2 or chat_id == 0 or (thread_id is not None and thread_id <= 0):
            continue
        destination = (chat_id, thread_id)
        if destination not in result:
            result.append(destination)
    return result


def log_ids_from_value(value: str | None) -> list[int]:
    """Backward-compatible helper for code/tests that only need chat IDs."""
    return list(dict.fromkeys(chat_id for chat_id, _ in log_destinations_from_value(value)))


def _destination_label(destination: tuple[int, int | None]) -> str:
    chat_id, thread_id = destination
    return f"{chat_id} · тема {thread_id}" if thread_id is not None else f"{chat_id} · общий чат"


async def _log_destinations(db) -> dict[str, list[tuple[int, int | None]]]:
    rows: dict[str, list[tuple[int, int | None]]] = {}
    for category in LOG_CATEGORIES:
        setting = await db.get(AppSetting, f"log_chat_ids_{category}")
        destinations = log_destinations_from_value(setting.value if setting else "")
        if category == "main" and setting is None and cfg.log_chat_id:
            destinations = [(cfg.log_chat_id, None)]
        rows[category] = destinations
    return rows


async def _category_destinations(category: str) -> list[tuple[int, int | None]]:
    async with SessionFactory() as db:
        return (await _log_destinations(db))[category]


async def logs_menu_text():
    return (
        "🧾 Логи\n\n"
        "Выберите категорию, чтобы добавить или убрать получателя.\n"
        "Цифра на кнопке — сколько получателей уже добавлено.\n\n"
        "«Ответы ИИ» включают фрагменты переписки. Выбирайте доверенный чат. "
        "Текст в очереди удаляется после доставки или через сутки."
    )


@router.callback_query(F.data == "logs:menu")
async def logs_menu(c: CallbackQuery):
    if not await check_cb(c):
        return
    async with SessionFactory() as db:
        rows = await _log_destinations(db)
    buttons = [
        [(f"{label}: {len(rows[category])}", f"logs:category:{category}")]
        for category, label in LOG_CATEGORIES.items()
    ]
    await edit(c, await logs_menu_text(), kb(buttons))


@router.callback_query(F.data.startswith("logs:category:"))
async def logs_category(c: CallbackQuery, category_override: str | None = None):
    if not await check_cb(c):
        return
    category = category_override or c.data.split(":")[2]
    if category not in LOG_CATEGORIES:
        await c.answer("Неизвестная категория.", show_alert=True)
        return
    destinations = await _category_destinations(category)
    lines = [LOG_CATEGORIES[category], "", "Получатели:"]
    lines += (
        [f"• {_destination_label(destination)}" for destination in destinations]
        if destinations
        else ["• пока не добавлены"]
    )
    rows = [[("➕ Добавить чат или тему", f"logs:add:{category}")]]
    rows += [
        [
            (
                f"➖ Удалить {_destination_label((chat_id, thread_id))}",
                f"logs:remove:{category}:{chat_id}:{thread_id or 0}",
            )
        ]
        for chat_id, thread_id in destinations
    ]
    await edit(c, "\n".join(lines), kb(rows), screen=f"logs:category:{category}")


@router.callback_query(F.data.startswith("logs:add:"))
async def logs_add(c: CallbackQuery, state: FSMContext):
    if not await check_cb(c):
        return
    category = c.data.split(":")[2]
    if category not in LOG_CATEGORIES:
        await c.answer("Неизвестная категория.", show_alert=True)
        return
    await state.clear()
    await state.update_data(
        log_category=category,
        ui_chat_id=c.message.chat.id,
        ui_message_id=c.message.message_id,
        return_callback=cancel_return_for(c.data),
    )
    await state.set_state(Flow.log_chat_id)
    await edit(
        c,
        f"{LOG_CATEGORIES[category]}\n\nОтправьте ID чата или супергруппы. Чтобы направлять логи в тему форума, добавьте через двоеточие ID темы.\n\nПримеры:\n-1004351902275 — общий чат\n-1004351902275:108 — тема с ID 108.",
        CANCEL,
    )


@router.message(Flow.log_chat_id)
async def logs_add_save(m: Message, state: FSMContext):
    if not await check_msg(m) or not await private(m):
        return
    data = await state.get_data()
    category = data.get("log_category")
    parsed = log_destinations_from_value(m.text or "")
    if len(parsed) != 1:
        await prompt_message(
            m,
            state,
            "Неверный формат. Отправьте ID чата или пару ID_чата:ID_темы, например -1004351902275:108.",
        )
        return
    destination = parsed[0]
    chat_id, thread_id = destination
    target = _destination_label(destination)
    await delete_msg(m)
    try:
        kwargs = {"message_thread_id": thread_id} if thread_id is not None else {}
        await m.bot.send_message(
            chat_id, "✅ Проверка связи: этот получатель добавлен для логов AiGoPushTg.", **kwargs
        )
    except Exception as exc:
        await finish_prompt(
            m,
            state,
            f"❌ Получатель не добавлен\n\n"
            f"Не удалось отправить тестовое сообщение в {target}. "
            f"Проверьте ID чата, ID темы и права бота.\n"
            f"Ошибка: {type(exc).__name__}: {str(exc)[:300]}",
            kb([[("🧾 Все логи", "logs:menu")]]),
        )
        return
    async with SessionFactory() as db:
        key = f"log_chat_ids_{category}"
        setting = await db.get(AppSetting, key)
        destinations = log_destinations_from_value(setting.value if setting else "")
        if category == "main" and setting is None and cfg.log_chat_id:
            destinations = [(cfg.log_chat_id, None)]
        if destination not in destinations:
            destinations.append(destination)
        value = ",".join(
            f"{target_chat}:{target_thread}" if target_thread is not None else str(target_chat)
            for target_chat, target_thread in destinations
        )
        if setting:
            setting.value = value
        else:
            db.add(AppSetting(key=key, value=value))
        await db.commit()
    await finish_prompt(
        m,
        state,
        f"✅ Получатель добавлен\n\n{target} — категория «{LOG_CATEGORIES[category]}».",
        kb([[("🧾 Все логи", "logs:menu")]]),
    )


def _parse_destination(parts: list[str]) -> tuple[str, tuple[int, int | None]] | None:
    if len(parts) != 5:
        return None
    category, chat_raw, thread_raw = parts[2], parts[3], parts[4]
    if category not in LOG_CATEGORIES:
        return None
    try:
        return category, (int(chat_raw), int(thread_raw) or None)
    except ValueError:
        return None


@router.callback_query(F.data.startswith("logs:remove:"))
async def logs_remove(c: CallbackQuery):
    if not await check_cb(c):
        return
    parsed = _parse_destination(c.data.split(":"))
    if parsed is None:
        await c.answer("Некорректный получатель.", show_alert=True)
        return
    category, destination = parsed
    await edit(
        c,
        f"🗑 Удалить получателя?\n\n"
        f"{LOG_CATEGORIES[category]}\n{_destination_label(destination)}\n\n"
        "Логи этой категории перестанут приходить в этот чат.",
        kb(
            [
                [
                    (
                        "✅ Да, удалить",
                        f"logs:removeconfirm:{category}:{destination[0]}:{destination[1] or 0}",
                    )
                ],
            ]
        ),
        cancel_to=f"logs:category:{category}",
    )


@router.callback_query(F.data.startswith("logs:removeconfirm:"))
async def logs_remove_confirm(c: CallbackQuery):
    if not await check_cb(c):
        return
    parsed = _parse_destination(c.data.split(":"))
    if parsed is None:
        await c.answer("Некорректный получатель.", show_alert=True)
        return
    category, destination = parsed
    async with SessionFactory() as db:
        key = f"log_chat_ids_{category}"
        setting = await db.get(AppSetting, key)
        destinations = log_destinations_from_value(setting.value if setting else "")
        destinations = [item for item in destinations if item != destination]
        value = ",".join(
            f"{chat_id}:{thread_id}" if thread_id is not None else str(chat_id)
            for chat_id, thread_id in destinations
        )
        if setting:
            setting.value = value
        else:
            db.add(AppSetting(key=key, value=value))
        await cancel_destination(db, category, *destination)
        await db.commit()
    await logs_category(c, category)
