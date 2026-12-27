"""Read-only reply journal and settings simulator for a private admin panel."""

from __future__ import annotations

import asyncio
import logging

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select

from app.bot.accounts_info import connection_label
from app.bot.core import (
    CANCEL,
    Flow,
    check_cb,
    check_msg,
    delete_msg,
    edit,
    edit_anchor,
    kb,
    page_buttons,
    prompt_message,
    router,
    with_nav,
)
from app.services import reply_diagnostics, reply_simulator
from app.services.ai_responses import global_ai_enabled
from app.settings import get_settings
from app.storage.db import SessionFactory
from app.storage.models import Account, ChannelBinding, ChatBinding

logger = logging.getLogger(__name__)
_PAGE_SIZE = 10
_PRIVACY = (
    "Используйте вымышленный текст без личных данных. Бот попробует удалить ваше сообщение. "
    "Симулятор не сохраняет текст и не передаёт его модели или собеседнику."
)


def _redis():
    return Redis.from_url(
        get_settings().redis_url, decode_responses=True, socket_connect_timeout=3, socket_timeout=3
    )


def _title(binding) -> str:
    return " ".join(binding.title.split())[:40] or f"#{binding.id}"


def _fit(text: str) -> str:
    return text if len(text) <= 4000 else text[:3999] + "…"


@router.callback_query(F.data.regexp(r"^diag:journal:[0-9]+:[0-9]+$"))
async def journal(c: CallbackQuery):
    if not await check_cb(c):
        return
    aid, page = map(int, c.data.split(":")[2:])
    async with SessionFactory() as db:
        account = await db.get(Account, aid)
        if not account:
            await c.answer("Аккаунт не найден.", show_alert=True)
            return
        global_on = await global_ai_enabled(db)
    if not account.enabled:
        status = "аккаунт выключен"
    elif account.manual_pause:
        status = "аккаунт на паузе"
    else:
        status = connection_label(account)
    if account.learning_status in {"training", "stopping"}:
        status += " · идёт обучение"
    header = (
        f"🔎 Почему не ответил? · #{aid}\n"
        f"Сейчас {status}. Общий ИИ {'включён' if global_on else 'выключен'}, "
        f"ИИ аккаунта {'включён' if account.ai_enabled else 'выключен'}.\n\n"
        f"События · стр. {page + 1}\n"
    )
    await c.answer()
    try:
        async with asyncio.timeout(5), _redis() as redis:
            events, more = await reply_diagnostics.journal_page(redis, aid, page)
    except (RedisError, OSError, ValueError):
        events, more = "Журнал временно недоступен. Проверьте Redis и нажмите «Обновить».", False
    rows = page_buttons(f"diag:journal:{aid}", page, page + 1 + int(more))
    rows.append([("🔄 Обновить", c.data), ("🧪 Симулятор", f"diag:sim:{aid}")])
    await edit(c, _fit(header + (events or "Событий пока нет.")), kb(rows), answer_callback=False)


@router.callback_query(F.data.regexp(r"^diag:sim:[0-9]+$"))
async def simulator(c: CallbackQuery):
    if not await check_cb(c):
        return
    aid = int(c.data.split(":")[2])
    async with SessionFactory() as db:
        if not await db.get(Account, aid):
            await c.answer("Аккаунт не найден.", show_alert=True)
            return
    await edit(
        c,
        f"🧪 Симулятор · #{aid}\n\n"
        "Проверьте, как текущие настройки повлияют на ответ. "
        "Симулятор не вызывает ИИ, не публикует сообщения и не меняет настройки.\n\n"
        "Для проверки автоответчика без сохранённого диалога выберите «ЛС без привязки».",
        kb(
            [
                [("💬 Чаты и личные сообщения", f"diag:chats:{aid}:0")],
                [("📡 Новый пост канала", f"diag:channels:{aid}:0")],
                [("✉️ ЛС без привязки", f"diag:input:{aid}:0:private")],
                [("🔎 Сравнить изменения до и после", f"policy:home:{aid}")],
            ]
        ),
    )


@router.callback_query(F.data.regexp(r"^diag:(chats|channels):[0-9]+:[0-9]+$"))
async def targets(c: CallbackQuery):
    if not await check_cb(c):
        return
    _, route, account_id, page_number = c.data.split(":")
    aid, page = int(account_id), int(page_number)
    channels = route == "channels"
    model = ChannelBinding if channels else ChatBinding
    async with SessionFactory() as db:
        if not await db.get(Account, aid):
            await c.answer("Аккаунт не найден.", show_alert=True)
            return
        query = (
            select(model)
            .where(model.account_id == aid)
            .order_by(model.title, model.id)
            .offset(page * _PAGE_SIZE)
            .limit(_PAGE_SIZE + 1)
        )
        entries = list((await db.scalars(query)).all())
    heading = "📡 Новый пост канала" if channels else "💬 Чаты и личные сообщения"
    text = f"{heading} · #{aid} · стр. {page + 1}\n\n"
    rows = []
    for entry in entries[:_PAGE_SIZE]:
        active = entry.enabled and (not channels or entry.reply_enabled)
        marker = "🟢" if active else "⚪"
        if channels:
            label, action = _title(entry), f"diag:post:{aid}:{entry.id}"
        elif entry.chat_id > 0:
            label, action = f"ЛС · {_title(entry)}", f"diag:input:{aid}:{entry.id}:dm"
        else:
            label, action = f"Группа · {_title(entry)}", f"diag:group:{aid}:{entry.id}"
        rows.append([(f"{marker} {label}", action)])
    if entries:
        text += "🟢 Включено · ⚪ Выключено\nВыберите запись для проверки. Настройки останутся прежними."
    elif not page and not channels:
        text += "Сохранённых диалогов пока нет. Можно проверить личное сообщение без привязки."
        rows.append([("✉️ ЛС без привязки", f"diag:input:{aid}:0:private")])
    else:
        text += "Здесь пока нет записей."
    pages = page + 1 + int(len(entries) > _PAGE_SIZE)
    rows += page_buttons(f"diag:{route}:{aid}", page, pages)
    await edit(c, text, kb(rows))


@router.callback_query(F.data.regexp(r"^diag:group:[0-9]+:[0-9]+$"))
async def group_mode(c: CallbackQuery):
    if not await check_cb(c):
        return
    aid, bid = map(int, c.data.split(":")[2:])
    async with SessionFactory() as db:
        binding = await db.get(ChatBinding, bid)
    if not binding or binding.account_id != aid or binding.chat_id >= 0:
        await c.answer("Группа недоступна. Выберите другую.", show_alert=True)
        return
    await edit(
        c,
        f"👥 {_title(binding)} · #{aid}\n\nВыберите тип входящего сообщения. "
        "Упоминание аккаунта симулятор определит по тексту.",
        kb(
            [
                [("💬 Обычное сообщение", f"diag:input:{aid}:{bid}:normal")],
                [("↩️ Ответ на моё", f"diag:input:{aid}:{bid}:reply")],
            ]
        ),
    )


@router.callback_query(F.data.regexp(r"^diag:input:[0-9]+:[0-9]+:(dm|normal|reply|private)$"))
async def prompt(c: CallbackQuery, state: FSMContext):
    if not await check_cb(c):
        return
    _, _, account_id, binding_id, mode = c.data.split(":")
    aid, bid = int(account_id), int(binding_id)
    async with SessionFactory() as db:
        account = await db.get(Account, aid)
        binding = await db.get(ChatBinding, bid) if bid else None
    if not account or (mode == "private") != (bid == 0):
        await c.answer("Параметры проверки устарели.", show_alert=True)
        return
    hint = ""
    if mode == "private":
        title, origin = "ЛС без привязки", f"diag:sim:{aid}"
    elif not binding or binding.account_id != aid or (binding.chat_id > 0) != (mode == "dm"):
        await c.answer("Диалог недоступен. Выберите другой.", show_alert=True)
        return
    elif mode == "dm":
        title, origin = f"ЛС · {_title(binding)}", f"diag:chats:{aid}:0"
    else:
        kind = "Ответ на моё" if mode == "reply" else "Обычное сообщение"
        title, origin = f"{kind} · {_title(binding)}", f"diag:group:{aid}:{bid}"
        if mode == "normal" and account.username:
            hint = f" Для проверки упоминания добавьте @{account.username.lstrip('@')}."
    await state.clear()
    await state.update_data(
        ui_chat_id=c.message.chat.id,
        ui_message_id=c.message.message_id,
        return_callback=origin,
        simulation_route=c.data,
    )
    await state.set_state(Flow.simulation_text)
    await edit(
        c,
        f"🧪 {title} · #{aid}\n\nПришлите пример входящего сообщения до 4096 символов.{hint}\n\n"
        + _PRIVACY,
        CANCEL,
    )


async def _result(aid: int, bid: int, mode: str, retry: str, incoming: str = ""):
    kind = mode if mode in {"channel", "private"} else "chat"
    scenario = {
        "private": "ЛС без привязки",
        "dm": "Личное сообщение",
        "normal": "Обычное сообщение",
        "reply": "Ответ на моё",
        "channel": "Новый пост канала",
    }[mode]
    try:
        async with SessionFactory() as db, asyncio.timeout(5), _redis() as redis:
            if bid:
                target = await db.get(ChannelBinding if kind == "channel" else ChatBinding, bid)
                if target and target.account_id == aid:
                    scenario += f" · {_title(target)}"
            result = await reply_simulator.simulate(
                db,
                redis,
                aid=aid,
                kind=kind,
                binding_id=bid,
                incoming=incoming,
                reply_to_me=mode == "reply",
            )
    except (RedisError, OSError):
        result = "Проверка временно недоступна. Проверьте Redis и попробуйте ещё раз."
    except Exception as exc:
        # Don't leak operator input, including through exception strings.
        logger.warning("Simulation failed for account %s (%s)", aid, type(exc).__name__)
        result = "Не удалось проверить настройки. Выберите сценарий заново."
    rows = [
        [("↻ Попробовать ещё", retry)],
        [("🧪 Другой сценарий", f"diag:sim:{aid}")],
        [("🔎 Почему не ответил?", f"diag:journal:{aid}:0")],
    ]
    return _fit(f"🧪 Результат проверки · #{aid}\n{scenario}\n\n{result}"), kb(rows)


@router.message(Flow.simulation_text)
async def simulate_text(m: Message, state: FSMContext):
    if not await check_msg(m):
        return
    text = m.text or ""
    if not text.strip() or len(text) > 4096:
        await prompt_message(m, state, "Нужен текст от 1 до 4096 символов.\n\n" + _PRIVACY)
        return
    await delete_msg(m)
    data = await state.get_data()
    await state.clear()
    retry = data["simulation_route"]
    _, _, aid, bid, mode = retry.split(":")
    result, keyboard = await _result(int(aid), int(bid), mode, retry, text.strip())
    if not await edit_anchor(m.bot, data, result, keyboard):
        await m.answer(result, reply_markup=with_nav(keyboard, None))


@router.callback_query(F.data.regexp(r"^diag:post:[0-9]+:[0-9]+$"))
async def simulate_post(c: CallbackQuery):
    if not await check_cb(c):
        return
    aid, bid = map(int, c.data.split(":")[2:])
    await c.answer()
    result, keyboard = await _result(aid, bid, "channel", c.data)
    await edit(c, result, keyboard, answer_callback=False)
