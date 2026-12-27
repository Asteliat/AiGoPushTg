"""Account context learning and persona overrides."""

from __future__ import annotations

from app.bot.core import CANCEL
from app.bot.core import Flow
from app.bot.core import check_cb
from app.bot.core import check_msg
from app.bot.core import edit
from app.bot.core import finish_prompt
from app.bot.core import kb
from app.bot.core import private
from app.bot.core import prompt_message
from app.bot.core import router
from app.bot.navigation import cancel_return_for
from app.services.ai_responses import global_ai_enabled
from app.services.secrets import read_api_key
from app.storage.db import SessionFactory
from app.storage.models import AIAgent
from app.storage.models import Account
from app.services.learning_access import approval_token, chat_scope, reset_learning, selected_chats
from app.settings import get_settings
from app.workers.redis_keys import learning_buffer
from redis.asyncio import Redis
from urllib.parse import urlsplit
import logging
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from datetime import datetime, timedelta
from datetime import timezone


@router.callback_query(F.data.startswith("acc:learnprompt:"))
async def acc_learning_prompt(c, account_id: int | None = None):
    if not await check_cb(c):
        return
    aid = account_id if account_id is not None else int(c.data.split(":")[2])
    async with SessionFactory() as db:
        account = await db.get(Account, aid)
    if not account:
        await c.answer("Аккаунт не найден", show_alert=True)
        return
    prompt = account.learning_prompt or ""
    shown = (
        prompt[:3000]
        if prompt.strip()
        else "Контекст пока не сохранён. Можно запустить обучение или добавить текст вручную."
    )
    training_active = account.learning_status == "training"
    training_stopping = account.learning_status == "stopping"
    buttons = [[("✏️ Редактировать контекст", f"acc:context:edit:{aid}")]]
    if training_active:
        buttons.append([("⏹ Завершить со сводкой", f"learn:stop:{aid}")])
    elif not training_stopping:
        buttons.append([("🧠 Запустить / повторить обучение", f"acc:learn:{aid}")])
    if prompt.strip() and not training_active and not training_stopping:
        buttons.append([("🗑 Очистить контекст", f"acc:context:clear:{aid}")])
    await edit(c, f"🧠 Контекст обучения · аккаунт #{aid}\n\n{shown}", kb(buttons))


@router.callback_query(F.data.startswith("acc:context:edit:"))
async def acc_context_edit_start(c, state: FSMContext):
    if not await check_cb(c):
        return
    aid = int(c.data.split(":")[3])
    async with SessionFactory() as db:
        account = await db.get(Account, aid)
    if not account:
        await c.answer("Аккаунт не найден", show_alert=True)
        return
    if account.learning_status in {"training", "stopping"}:
        await c.answer(
            "Сначала завершите или остановите обучение, чтобы не потерять изменения.",
            show_alert=True,
        )
        return
    await state.clear()
    await state.update_data(
        ui_chat_id=c.message.chat.id,
        ui_message_id=c.message.message_id,
        return_callback=cancel_return_for(c.data),
        context_account_id=aid,
    )
    await state.set_state(Flow.learning_prompt_edit)
    await edit(
        c,
        f"Редактирование контекста аккаунта #{aid}\nОтправьте новый текст одним сообщением (до 3500 символов). Старый контекст останется, пока вы не отправите новый. Для отмены нажмите кнопку ниже.",
        CANCEL,
    )


@router.message(Flow.learning_prompt_edit)
async def acc_context_edit_save(m: Message, state: FSMContext):
    if not await check_msg(m) or not await private(m):
        return
    value = (m.text or "").strip()
    data = await state.get_data()
    if not value or len(value) > 3500:
        await prompt_message(
            m,
            state,
            "Контекст должен содержать от 1 до 3500 символов. Отправьте исправленный текст или нажмите «Отмена».",
        )
        return
    async with SessionFactory() as db:
        account = await db.get(Account, data["context_account_id"])
        if not account:
            await finish_prompt(m, state, "Аккаунт не найден.", kb([]))
            return
        account.learning_prompt = value
        await db.commit()
    aid = data["context_account_id"]
    await finish_prompt(
        m,
        state,
        "Контекст сохранён. Он применяется только к этому аккаунту.",
        kb(
            [
                [("📋 Открыть контекст", f"acc:learnprompt:{aid}")],
            ]
        ),
    )


@router.callback_query(F.data.startswith("acc:context:clear:"))
async def acc_context_clear_confirm(c):
    if not await check_cb(c):
        return
    aid = int(c.data.split(":")[3])
    async with SessionFactory() as db:
        account = await db.get(Account, aid)
    if not account:
        await c.answer("Аккаунт не найден", show_alert=True)
        return
    if account.learning_status in {"training", "stopping"}:
        await c.answer("Сначала завершите или остановите обучение.", show_alert=True)
        return
    await edit(
        c,
        f"Очистить сохранённый контекст обучения аккаунта #{aid}? Переписка в Telegram не удаляется.",
        kb(
            [
                [("🗑 Да, очистить", f"acc:context:clearconfirm:{aid}")],
            ]
        ),
        cancel_to=f"acc:learnprompt:{aid}",
    )


@router.callback_query(F.data.startswith("acc:context:clearconfirm:"))
async def acc_context_clear(c):
    if not await check_cb(c):
        return
    aid = int(c.data.split(":")[3])
    async with SessionFactory() as db:
        account = await db.get(Account, aid)
        if not account:
            await c.answer("Аккаунт не найден", show_alert=True)
            return
        if account.learning_status in {"training", "stopping"}:
            await c.answer("Обучение уже идёт; контекст не очищен.", show_alert=True)
            return
        account.learning_prompt = ""
        await db.commit()
    await edit(
        c,
        f"Контекст аккаунта #{aid} очищен.",
        kb(
            [
                [("🧠 Открыть контекст", f"acc:learnprompt:{aid}")],
            ]
        ),
    )


@router.callback_query(F.data.startswith("acc:personaoverride:"))
async def acc_persona_override_start(c, state: FSMContext):
    if not await check_cb(c):
        return
    aid = int(c.data.split(":")[2])
    async with SessionFactory() as db:
        account = await db.get(Account, aid)
    if not account:
        await c.answer("Аккаунт не найден", show_alert=True)
        return
    await state.clear()
    await state.update_data(
        ui_chat_id=c.message.chat.id,
        ui_message_id=c.message.message_id,
        return_callback=cancel_return_for(c.data),
        persona_override_account_id=aid,
    )
    await state.set_state(Flow.persona_override)
    current = account.persona_style_override or "не заданы"
    await edit(
        c,
        f"Индивидуальные правила аккаунта #{aid}\n\nТекущие: {current[:1200]}\n\nОтправьте новый текст до 3500 символов. Для очистки отправьте /clear.",
        CANCEL,
    )


@router.message(Flow.persona_override)
async def acc_persona_override_save(m: Message, state: FSMContext):
    if not await check_msg(m) or not await private(m):
        return
    value = (m.text or "").strip()
    data = await state.get_data()
    if value == "/clear":
        value = ""
    elif not value or len(value) > 3500:
        await prompt_message(m, state, "Введите от 1 до 3500 символов или /clear для очистки.")
        return
    async with SessionFactory() as db:
        account = await db.get(Account, data["persona_override_account_id"])
        if not account:
            await finish_prompt(m, state, "Аккаунт не найден.", kb([]))
            return
        account.persona_style_override = value
        await db.commit()
    aid = data["persona_override_account_id"]
    await finish_prompt(
        m,
        state,
        f"Индивидуальные правила аккаунта #{aid} сохранены.",
        kb(
            [
                [("👤 К аккаунту", f"acc:view:{aid}")],
            ]
        ),
    )


@router.callback_query(F.data.startswith("acc:learn:"))
async def acc_learning_menu(c, account_id: int | None = None):
    if not await check_cb(c):
        return
    aid = account_id if account_id is not None else int(c.data.split(":")[2])
    async with SessionFactory() as db:
        account = await db.get(Account, aid)
        chat_count = len(await selected_chats(db, aid))
        agent = await db.get(AIAgent, account.ai_agent_id) if account and account.ai_agent_id else None
        enabled_agent = agent and agent.enabled and read_api_key(agent).strip()
        ai_on = await global_ai_enabled(db)
    if not account:
        await c.answer("Аккаунт не найден", show_alert=True)
        return
    learning = account.learning_status in {"training", "stopping"}
    requirements = []
    if not get_settings().history_learning_enabled:
        requirements.append("сбор истории отключён на сервере. Можно задать контекст вручную")
    if not account.ai_enabled:
        requirements.append("включите ИИ аккаунта")
    if not account.enabled:
        requirements.append("включите аккаунт")
    if account.manual_pause:
        requirements.append("возобновите работу аккаунта")
    if account.reply_mode != "manual":
        requirements.append("переключите режим на «Ручной»")
    if not chat_count:
        requirements.append("загрузите чаты и включите хотя бы один")
    if not ai_on or not enabled_agent:
        requirements.append("включите глобальный ИИ и настройте ИИ-агента")
    lines = [
        f"🧠 Автообучение · аккаунт #{aid}",
        "",
        "Контекст: сохранён" if account.learning_prompt.strip() else "Контекст: пока не задан",
    ]
    if learning:
        lines.append(
            "Статус: обучение выполняется."
            if account.learning_status == "training"
            else "Статус: обучение останавливается."
        )
    elif requirements:
        lines += ["", "Для запуска необходимо:"] + [f"• {item}" for item in requirements]
    else:
        lines += [
            "",
            "Готово к запуску. Перед стартом подтвердите право передавать сообщения выбранному ИИ-провайдеру.",
        ]
    rows = [[("🧠 Контекст обучения", f"acc:learnprompt:{aid}")]]
    if learning:
        if account.learning_status == "training":
            rows.append([("⏹ Завершить со сводкой", f"learn:stop:{aid}")])
        rows.append([("Отменить и удалить буфер", f"learn:discard:{aid}")])
    elif not requirements:
        rows.append([("▶️ Запустить автообучение", f"learn:confirm:{aid}")])
    await edit(c, "\n".join(lines), kb(rows))


@router.callback_query(F.data.startswith("learn:confirm:"))
@router.callback_query(F.data.startswith("learn:start:"))
async def acc_learning_confirm(c):
    if not await check_cb(c):
        return
    if not get_settings().history_learning_enabled:
        await c.answer("Сбор истории отключён на сервере.", show_alert=True)
        return
    parts = c.data.split(":")
    aid = int(parts[2])
    async with SessionFactory() as db:
        account = await db.get(Account, aid, with_for_update=True)
        if not (account and account.enabled and not account.manual_pause and account.ai_enabled
                and account.reply_mode == "manual" and account.learning_status == "idle"
                and account.ai_agent_id and await global_ai_enabled(db)):
            await c.answer("Проверьте режим, состояние аккаунта и настройки ИИ.", show_alert=True)
            return
        agent = await db.get(AIAgent, account.ai_agent_id)
        chats = await selected_chats(db, aid)
        if not (chats and agent and agent.enabled and agent.base_url and agent.model and read_api_key(agent).strip()):
            await c.answer("Сначала выберите чаты и настройте агента.", show_alert=True)
            return
        scope = chat_scope(chats)
        token = approval_token(aid, agent, scope)
        if parts[1] == "confirm":
            try:
                host = urlsplit(agent.base_url).hostname
            except ValueError:
                host = None
            if not host:
                await c.answer("Проверьте адрес ИИ-провайдера.", show_alert=True)
                return
            titles = ", ".join(b.title for b in chats)
            if len(titles) > 2500:
                await c.answer("Сократите выбор для проверки полного списка чатов.", show_alert=True)
                return
            await edit(
                c,
                f"🧠 Обучение аккаунта #{aid} · {len(chats)} чатов\n{titles}\n\n"
                f"Текст сообщений получит агент «{agent.name}» на сервере {host}. "
                "До трёх дней собирается выборка из истории и новых сообщений. "
                "Итоговая сводка будет доступна аккаунту. "
                "Запускайте только для разрешённых данных с действующими согласиями всех участников.",
                kb([[(f"Подтверждаю · до {limit} сообщений", f"learn:start:{aid}:{limit}:{token}")]
                    for limit in (500, 1000)]),
                cancel_to=f"acc:learn:{aid}",
            )
            return
        if len(parts) != 5 or parts[3] not in {"500", "1000"} or parts[4] != token:
            await c.answer("Настройки изменились. Подтвердите заново.", show_alert=True)
            return
        now = datetime.now(timezone.utc)
        account.learning_agent_id, account.learning_agent_url = agent.id, agent.base_url
        account.learning_chat_ids = scope
        account.learning_status = "training"
        account.learning_started_at = now
        account.learning_ends_at = now + timedelta(days=3)
        account.learning_limit = int(parts[3])
        await db.commit()
    await acc_learning_menu(c, aid)


@router.callback_query(F.data.startswith("learn:stop:"))
@router.callback_query(F.data.startswith("learn:discard:"))
async def acc_learning_stop(c):
    if not await check_cb(c):
        return
    aid = int(c.data.split(":")[2])
    discard = c.data.startswith("learn:discard:")
    async with SessionFactory() as db:
        account = await db.get(Account, aid, with_for_update=True)
        if not account or account.learning_status not in {"training", "stopping"}:
            await c.answer("Нет активного обучения.", show_alert=True)
            return
        started = account.learning_started_at
        if discard:
            reset_learning(account)
        else:
            account.learning_status = "stopping"
        await db.commit()
    if discard and started:
        try:
            async with Redis.from_url(get_settings().redis_url, socket_timeout=3) as redis:
                await redis.delete(learning_buffer(aid, int(started.timestamp() * 1_000_000)))
        except Exception:
            logging.exception("Could not clear the cancelled learning buffer for account %s", aid)
            await edit(c, "Обучение отменено. Redis недоступен, проверьте удаление буфера.", kb([]))
            return
    await acc_learning_menu(c, aid)
