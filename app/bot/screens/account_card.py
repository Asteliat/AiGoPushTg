"""Account card: one screen with the state summary and the way into its submenus."""

from __future__ import annotations

from aiogram import F
from aiogram.types import CallbackQuery

from app.bot.accounts_info import (
    chat_and_channel_counts,
    connection_label,
    learning_label,
    neighbour_account_ids,
)
from app.bot.core import check_cb, edit, kb, router
from app.services.ai_responses import global_ai_enabled
from app.services.notifications import replies_configured
from app.services.secrets import read_api_key
from app.storage.db import SessionFactory
from app.storage.models import Account, AIAgent, AppSetting, Persona


def _agent_label(agent: AIAgent | None) -> str:
    if not agent:
        return "не назначен"
    status = "включён" if agent.enabled else "выключен"
    key = "ключ задан" if read_api_key(agent).strip() else "⚠️ ключ недоступен"
    if not (agent.base_url or "").strip() or not (agent.model or "").strip():
        key += " · проверьте адрес API и модель"
    return f"{agent.name} · {status} · {key}"


async def _autoresponder_label(db, account: Account) -> str:
    prefix = f"autoresponder.{account.id}."
    enabled = await db.get(AppSetting, prefix + "enabled")
    if not enabled or enabled.value.lower() not in {"1", "true", "yes", "on"}:
        return "выключен"
    response = await db.get(AppSetting, prefix + "response")
    if not response or not response.value.strip():
        return "нет текста ответа"
    if not account.enabled or account.manual_pause:
        return "настроен, аккаунт остановлен"
    if account.ai_enabled:
        return "приостановлен, ИИ аккаунта включён"
    return "включён для личных сообщений"


@router.callback_query(F.data.startswith("acc:view:"))
async def acc_view(c: CallbackQuery, account_id: int | None = None):
    if not await check_cb(c):
        return
    aid = account_id if account_id is not None else int(c.data.split(":")[2])
    try:
        text, keyboard = await _account_card(aid)
    except LookupError:
        await c.answer("Аккаунт не найден", show_alert=True)
        return
    await edit(c, text, keyboard, screen=f"acc:view:{aid}")


async def _account_card(account_id: int):
    """Card text and keyboard; raises LookupError when the account is gone."""
    async with SessionFactory() as db:
        account = await db.get(Account, account_id)
        if account is None:
            raise LookupError(account_id)
        agent = await db.get(AIAgent, account.ai_agent_id) if account.ai_agent_id else None
        persona = await db.get(Persona, account.persona_id) if account.persona_id else None
        global_on = await global_ai_enabled(db)
        autoresponder = await _autoresponder_label(db, account)
        drafts = ""
        if account.reply_mode == "manual":
            drafts = (
                "📨 Уведомления о черновиках настроены\n" if await replies_configured(db)
                else "📥 Черновики доступны в главном меню. Уведомления не настроены.\n"
            )
    chats, channels = await chat_and_channel_counts(account_id)
    previous_id, next_id = await neighbour_account_ids(account_id)

    username = f"@{account.username}" if account.username else "без username"
    ai_state = "включён" if account.ai_enabled else "выключен"
    reply_mode = "автоматически" if account.reply_mode == "automatic" else "вручную"
    channel_mode = "автоматически" if account.channel_reply_mode == "automatic" else "вручную"
    status = connection_label(account) if account.enabled else "⚪ выключен"
    text = (
        f"👤 #{account.id} · {account.display_name}\n"
        f"{status} · {username}\n\n"
        f"🧠 Общий ИИ {'включён' if global_on else 'выключен'} · ИИ аккаунта {ai_state}\n"
        f"🤖 Агент: {_agent_label(agent)}\n"
        f"🎭 Персона: {persona.name if persona else 'не назначена'}\n"
        f"💬 Активных чатов: {chats} · ответы {reply_mode}\n"
        f"{drafts}"
        f"📡 Каналов: {channels} · комментарии по умолчанию {channel_mode}\n"
        f"✉️ Автоответчик: {autoresponder}\n"
        f"📚 Обучение: {learning_label(account)}"
    )
    rows = [
        [
            ("🧠 ИИ и агент", f"acc:menu:ai:{account.id}"),
            ("📚 Обучение", f"acc:menu:learn:{account.id}"),
        ],
        [("💬 Чаты", f"chat:account:{account.id}"), ("📡 Каналы", f"channel:account:{account.id}")],
        [
            ("🔎 Почему не ответил?", f"diag:journal:{account.id}:0"),
            ("🧪 Симулятор", f"diag:sim:{account.id}"),
        ],
        [("🕒 Расписание, шаблоны и версии", f"policy:home:{account.id}")],
        [
            ("🎯 Триггеры", f"trigger:account:{account.id}"),
            ("✉️ Написать", f"acc:sendmessage:{account.id}"),
        ],
        [("🔗 Вступить по ссылке", f"chat:joinlink:{account.id}")],
        [("🪪 Профиль и прокси", f"acc:profile:{account.id}")],
    ]
    if account.enabled:
        rows.append(
            [
                ("▶️ Продолжить" if account.manual_pause else "⏸ Пауза", f"acc:pause:{account.id}"),
                ("⛔ Выключить", f"acc:toggle:{account.id}"),
            ]
        )
    else:
        rows.append([("🟢 Включить аккаунт", f"acc:toggle:{account.id}")])
    if previous_id is not None and next_id is not None:
        switch = [(f"‹ Аккаунт #{previous_id}", f"acc:view:{previous_id}")]
        if previous_id != next_id:
            switch.append((f"Аккаунт #{next_id} ›", f"acc:view:{next_id}"))
        rows.append(switch)
    return text, kb(rows)
