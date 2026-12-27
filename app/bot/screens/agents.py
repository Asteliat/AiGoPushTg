"""AI agents, providers and assignment to accounts."""

from __future__ import annotations

from app.bot.core import CANCEL
from app.bot.core import Flow
from app.bot.core import check_cb
from app.bot.core import check_msg
from app.bot.core import delete_msg
from app.bot.core import edit
from app.bot.core import finish_prompt
from app.bot.core import kb
from app.bot.core import private
from app.bot.core import prompt_message
from app.bot.core import router
from app.bot.core import reply_screen
from app.bot.navigation import cancel_return_for
from app.services.ai_responses import global_ai_enabled
from app.services.secrets import encrypt_secret, encryption_available, read_api_key
from app.storage.db import SessionFactory
from app.storage.models import AIAgent
from app.storage.models import Account
from app.storage.models import AppSetting
from aiogram import F
from sqlalchemy import select

AGENT_EDIT_LABELS = {
    "url": "Адрес API",
    "model": "Модель",
    "key": "API-ключ",
    "timeout": "Тайм-аут",
}


@router.message(F.text == "🤖 ИИ-агенты")
async def agents(m):
    if not await check_msg(m):
        return
    await agents_screen(m)


async def _agents_overview():
    """Agents, the global AI switch and how many accounts run their own AI."""
    async with SessionFactory() as db:
        agents = list((await db.scalars(select(AIAgent).order_by(AIAgent.id))).all())
        global_on = await global_ai_enabled(db)
        enabled_count = len(
            (await db.scalars(select(Account).where(Account.ai_enabled.is_(True)))).all()
        )
        total_accounts = len((await db.scalars(select(Account))).all())
    return agents, global_on, enabled_count, total_accounts


def _agents_keyboard(agents, global_on: bool, enabled_count: int, total_accounts: int):
    all_accounts_ai = total_accounts > 0 and enabled_count == total_accounts
    buttons = [
        [
            (
                f"{'⭐ ' if agent.is_default else ''}{'🟢' if agent.enabled else '⚪'} {agent.name[:35]}",
                f"agent:view:{agent.id}",
            )
        ]
        for agent in agents
    ]
    buttons.append([("➕ Добавить агента", "agent:add")])
    buttons.append([("💳 Расходы и лимиты ИИ", "budget:report:day:agent:0")])
    buttons.append(
        [("🌐 Выключить общий ИИ" if global_on else "🌐 Включить общий ИИ", "agent:global")]
    )
    if total_accounts:
        buttons.append(
            [
                (
                    "👥 Выключить ИИ у всех" if all_accounts_ai else "👥 Включить ИИ у всех",
                    "agent:accounts_toggle",
                )
            ]
        )
        if any(agent.enabled for agent in agents):
            buttons.append([("🔀 Назначить агента всем", "agent:assignall")])
    return kb(buttons)


def _agents_text(global_on: bool, enabled_count: int, total_accounts: int) -> str:
    return (
        "🤖 ИИ-агенты\n\n"
        f"Общий ИИ: {'включён' if global_on else 'выключен'}\n"
        f"ИИ у аккаунтов: {enabled_count} из {total_accounts}\n"
        "\nОткройте агента, чтобы настроить модель и ответы. Общий ИИ нужен всем аккаунтам, у каждого есть и свой переключатель."
    )


async def agents_screen(m):
    agents, global_on, enabled_count, total_accounts = await _agents_overview()
    keyboard = _agents_keyboard(agents, global_on, enabled_count, total_accounts)
    await reply_screen(
        m, "agent:menu", _agents_text(global_on, enabled_count, total_accounts), keyboard
    )


@router.callback_query(F.data == "agent:menu")
async def agents_cb(c):
    if not await check_cb(c):
        return
    agents, global_on, enabled_count, total_accounts = await _agents_overview()
    await edit(
        c,
        _agents_text(global_on, enabled_count, total_accounts),
        _agents_keyboard(agents, global_on, enabled_count, total_accounts),
        screen="agent:menu",
    )


@router.callback_query(F.data == "agent:accounts_toggle")
async def accounts_ai_toggle(c):
    if not await check_cb(c):
        return
    async with SessionFactory() as db:
        accounts = list((await db.scalars(select(Account))).all())
    enable = not bool(accounts) or not all(a.ai_enabled for a in accounts)
    enabled_count = sum(1 for account in accounts if account.ai_enabled)
    action = "включить" if enable else "выключить"
    await edit(
        c,
        f"⚠️ ИИ у аккаунтов\n\n"
        f"Сейчас: {enabled_count} из {len(accounts)}.\n"
        f"{action.capitalize()} ИИ у всех аккаунтов? Переключатель изменится сразу у всех.",
        kb(
            [
                [(f"✅ Да, {action} у всех", f"agent:accounts_toggle_confirm:{int(enable)}")],
            ]
        ),
        cancel_to="agent:menu",
    )


@router.callback_query(F.data.startswith("agent:accounts_toggle_confirm"))
async def accounts_ai_toggle_confirm(c):
    if not await check_cb(c):
        return
    target = c.data.rsplit(":", 1)[-1]
    if target not in {"0", "1"}:
        await accounts_ai_toggle(c)
        return
    enable = target == "1"
    async with SessionFactory() as db:
        accounts = list((await db.scalars(select(Account))).all())
        for account in accounts:
            account.ai_enabled = enable
        await db.commit()
    await agents_cb(c)


@router.callback_query(F.data == "agent:global")
async def global_toggle(c):
    if not await check_cb(c):
        return
    async with SessionFactory() as db:
        on = await global_ai_enabled(db)
        total_accounts = len((await db.scalars(select(Account))).all())
    action = "выключить" if on else "включить"
    await edit(
        c,
        f"⚠️ Общий ИИ\n\n"
        f"Сейчас: {'включён' if on else 'выключен'}.\n"
        f"{action.capitalize()} общий ИИ? Он влияет на все аккаунты ({total_accounts}).",
        kb(
            [
                [(f"✅ Да, {action} общий ИИ", f"agent:globalconfirm:{int(not on)}")],
            ]
        ),
        cancel_to="agent:menu",
    )


@router.callback_query(F.data.startswith("agent:globalconfirm"))
async def global_toggle_confirm(c):
    if not await check_cb(c):
        return
    target = c.data.rsplit(":", 1)[-1]
    if target not in {"0", "1"}:
        await global_toggle(c)
        return
    async with SessionFactory() as db:
        s = await db.get(AppSetting, "ai_global_enabled")
        if not s:
            s = AppSetting(key="ai_global_enabled", value="false")
            db.add(s)
        s.value = "true" if target == "1" else "false"
        await db.commit()
    await agents_cb(c)


@router.callback_query(F.data == "agent:add")
async def agent_add(c, state):
    if not await check_cb(c):
        return
    await state.clear()
    await state.update_data(
        ui_chat_id=c.message.chat.id,
        ui_message_id=c.message.message_id,
        return_callback=cancel_return_for(c.data),
    )
    await state.set_state(Flow.agent_name)
    await edit(c, "➕ Новый агент\n\nВведите название агента, например Groq или OpenAI.", CANCEL)


@router.message(Flow.agent_name)
async def agent_name(m, state):
    if not await check_msg(m) or not await private(m):
        return
    name = (m.text or "").strip()
    if not name or len(name) > 80:
        await prompt_message(m, state, "Название должно содержать от 1 до 80 символов.")
        return
    async with SessionFactory() as db:
        if await db.scalar(select(AIAgent.id).where(AIAgent.name == name)):
            await prompt_message(m, state, "Такое название уже есть.")
            return
    await delete_msg(m)
    await state.update_data(name=name)
    await state.set_state(Flow.agent_url)
    await prompt_message(m, state, "Введите адрес API, например https://api.openai.com/v1")


@router.message(Flow.agent_url)
async def agent_url(m, state):
    if not await check_msg(m) or not await private(m):
        return
    v = (m.text or "").strip().rstrip("/")
    if not v.startswith("https://") and not (v.startswith("http://") and "localhost" in v):
        await prompt_message(m, state, "Нужен адрес с HTTPS (HTTP — только для localhost).")
        return
    await delete_msg(m)
    await state.update_data(url=v)
    await state.set_state(Flow.agent_key)
    await prompt_message(m, state, "Введите API-ключ. Сообщение будет удалено по возможности.")


@router.message(Flow.agent_key)
async def agent_key(m, state):
    if not await check_msg(m) or not await private(m):
        return
    v = (m.text or "").strip()
    await delete_msg(m)
    if len(v) < 5 or len(v) > 1000:
        await prompt_message(m, state, "Некорректная длина ключа.")
        return
    await state.update_data(key=v)
    await state.set_state(Flow.agent_model)
    await prompt_message(m, state, "Введите точное имя модели.")


@router.message(Flow.agent_model)
async def agent_model(m, state):
    if not await check_msg(m) or not await private(m):
        return
    v = (m.text or "").strip()
    if not v or len(v) > 160:
        await prompt_message(m, state, "Некорректное имя модели.")
        return
    await delete_msg(m)
    await state.update_data(model=v)
    await state.set_state(Flow.agent_timeout)
    await prompt_message(m, state, "Введите тайм-аут в секундах от 10 до 180.")


@router.message(Flow.agent_timeout)
async def agent_timeout(m, state):
    if not await check_msg(m) or not await private(m):
        return
    v = (m.text or "").strip()
    if not v.isdigit() or not 10 <= int(v) <= 180:
        await prompt_message(m, state, "Введите число от 10 до 180.")
        return
    d = await state.get_data()
    async with SessionFactory() as db:
        has = bool(await db.scalar(select(AIAgent.id)))
        a = AIAgent(
            name=d["name"],
            base_url=d["url"],
            api_key=encrypt_secret(d["key"]),
            model=d["model"],
            timeout_seconds=int(v),
            is_default=not has,
        )
        db.add(a)
        await db.commit()
        await db.refresh(a)
    await finish_prompt(
        m,
        state,
        f"✅ Агент сохранён\n\n«{a.name}» добавлен в список.",
        kb([[("🤖 Открыть агента", f"agent:view:{a.id}")]]),
    )


@router.callback_query(F.data == "agent:assignall")
async def assign_all_menu(c):
    if not await check_cb(c):
        return
    async with SessionFactory() as db:
        aa = list((await db.scalars(select(AIAgent).where(AIAgent.enabled.is_(True)))).all())
    await edit(
        c,
        "🔀 Назначить агента всем\n\n"
        + ("Выберите агента — его получат все аккаунты." if aa else "Включённых агентов нет."),
        kb([[(a.name, f"agent:assignall:{a.id}")] for a in aa]),
    )


@router.callback_query(F.data.startswith("agent:assignall:"))
async def assign_all_confirm(c):
    if not await check_cb(c):
        return
    aid = int(c.data.split(":")[2])
    async with SessionFactory() as db:
        agent = await db.get(AIAgent, aid)
        total_accounts = len((await db.scalars(select(Account))).all())
    if not agent or not agent.enabled:
        await c.answer("Агент не найден или выключен", show_alert=True)
        return
    await edit(
        c,
        f"⚠️ Назначить агента всем\n\n"
        f"«{agent.name}» получат все аккаунты ({total_accounts}). "
        "Агент также станет выбранным по умолчанию. Настройки ИИ аккаунтов сохранятся.",
        kb(
            [
                [("✅ Да, назначить всем", f"agent:assignallconfirm:{aid}")],
            ]
        ),
        cancel_to="agent:assignall",
    )


@router.callback_query(F.data.startswith("agent:assignallconfirm:"))
async def assign_all(c):
    if not await check_cb(c):
        return
    aid = int(c.data.split(":")[2])
    async with SessionFactory() as db:
        a = await db.get(AIAgent, aid)
        if not a or not a.enabled:
            await c.answer("Агент не найден или выключен", show_alert=True)
            return
        for account in (await db.scalars(select(Account))).all():
            account.ai_agent_id = aid
        for other in (await db.scalars(select(AIAgent))).all():
            other.is_default = other.id == aid
        await db.commit()
    await c.answer("Агент назначен всем аккаунтам.")
    await agents_cb(c)


@router.callback_query(F.data.startswith("agent:view:"))
async def agent_view(c, agent_id: int | None = None):
    if not await check_cb(c):
        return
    aid = agent_id if agent_id is not None else int(c.data.split(":")[2])
    async with SessionFactory() as db:
        a = await db.get(AIAgent, aid)
        if not a:
            await c.answer("Агент не найден", show_alert=True)
            return
        assigned = list((await db.scalars(select(Account).where(Account.ai_agent_id == aid))).all())
    key = read_api_key(a)
    masked = ("•" * min(12, len(key))) if key else "не задан"
    storage_note = (
        ""
        if encryption_available()
        else "\n⚠️ Ключ шифрования не задан: API-ключ хранится в открытом виде."
    )
    txt = (
        f"🤖 {a.name}\n\n"
        f"Статус: {'включён' if a.enabled else 'выключен'}\n"
        f"По умолчанию: {'да' if a.is_default else 'нет'}\n"
        f"Адрес API: {a.base_url}\n"
        f"Модель: {a.model}\n"
        f"API-ключ: {masked}\n"
        f"Тайм-аут: {a.timeout_seconds} сек.\n"
        f"Аккаунты: {', '.join('#' + str(x.id) for x in assigned) or 'нет'}"
        f"{storage_note}"
    )
    buttons = [
        [(("⏸ Отключить агента" if a.enabled else "▶️ Включить агента"), f"agent:toggle:{aid}")],
    ]
    if a.is_default:
        buttons.append([("✖️ Убрать статус по умолчанию", f"agent:unsetdefault:{aid}")])
    else:
        buttons.append([("⭐ Сделать агентом по умолчанию", f"agent:default:{aid}")])
    buttons.extend(
        [
            [("🎚 Вероятности и паузы", f"agent:runtime:menu:{aid}")],
            [
                ("✏️ Адрес API", f"agent:edit:url:{aid}"),
                ("✏️ Модель", f"agent:edit:model:{aid}"),
            ],
            [
                ("🔑 API-ключ", f"agent:edit:key:{aid}"),
                ("⏱ Тайм-аут", f"agent:edit:timeout:{aid}"),
            ],
            [("🗑 Удалить агента", f"agent:delete:{aid}")],
        ]
    )
    await edit(c, txt, kb(buttons), screen=f"agent:view:{aid}")


@router.callback_query(F.data.startswith("agent:toggle:"))
async def agent_toggle(c):
    if not await check_cb(c):
        return
    aid = int(c.data.split(":")[2])
    async with SessionFactory() as db:
        a = await db.get(AIAgent, aid)
        if not a:
            await c.answer("Агент не найден", show_alert=True)
            return
        a.enabled = not a.enabled
        await db.commit()
    await agent_view(c)


@router.callback_query(F.data.startswith("agent:default:"))
async def agent_default(c):
    if not await check_cb(c):
        return
    aid = int(c.data.split(":")[2])
    async with SessionFactory() as db:
        a = await db.get(AIAgent, aid)
        if not a or not a.enabled:
            await c.answer("Сначала включите агента", show_alert=True)
            return
        for x in (await db.scalars(select(AIAgent))).all():
            x.is_default = x.id == aid
        await db.commit()
    await agent_view(c)


@router.callback_query(F.data.startswith("agent:unsetdefault:"))
async def agent_unset_default(c):
    if not await check_cb(c):
        return
    aid = int(c.data.split(":")[2])
    async with SessionFactory() as db:
        a = await db.get(AIAgent, aid)
        if not a:
            await c.answer("Агент не найден", show_alert=True)
            return
        if not a.is_default:
            await c.answer("Этот агент уже не является агентом по умолчанию", show_alert=True)
            await agent_view(c)
            return
        a.is_default = False
        await db.commit()
    await agent_view(c)


@router.callback_query(F.data.startswith("agent:edit:"))
async def agent_edit_start(c, state):
    if not await check_cb(c):
        return
    _, _, field, aid = c.data.split(":")
    label = AGENT_EDIT_LABELS.get(field, "Значение")
    await state.clear()
    await state.update_data(
        edit_field=field,
        edit_aid=int(aid),
        ui_chat_id=c.message.chat.id,
        ui_message_id=c.message.message_id,
        return_callback=cancel_return_for(c.data),
    )
    await state.set_state(Flow.agent_edit)
    text = f"✏️ {label}\n\nОтправьте новое значение."
    if field == "key":
        text += " Сообщение будет удалено по возможности."
    await edit(c, text, CANCEL)


@router.message(Flow.agent_edit)
async def agent_edit_save(m, state):
    if not await check_msg(m) or not await private(m):
        return
    d = await state.get_data()
    field = d["edit_field"]
    v = (m.text or "").strip()
    if field == "key":
        await delete_msg(m)
        if len(v) < 5 or len(v) > 1000:
            await prompt_message(m, state, "Некорректный ключ.")
            return
    elif field == "url":
        v = v.rstrip("/")
        if not v.startswith("https://") and not (v.startswith("http://") and "localhost" in v):
            await prompt_message(m, state, "Нужен адрес с HTTPS (HTTP — только для localhost).")
            return
    elif field == "model":
        if not v or len(v) > 160:
            await prompt_message(m, state, "Некорректная модель.")
            return
    elif field == "timeout":
        if not v.isdigit() or not 10 <= int(v) <= 180:
            await prompt_message(m, state, "Введите число от 10 до 180.")
            return
        v = int(v)
    attr = {"url": "base_url", "model": "model", "key": "api_key", "timeout": "timeout_seconds"}[
        field
    ]
    async with SessionFactory() as db:
        a = await db.get(AIAgent, d["edit_aid"])
        if not a:
            await finish_prompt(m, state, "Агент не найден.")
            return
        if attr == "api_key":
            v = encrypt_secret(v)
        setattr(a, attr, v)
        await db.commit()
    label = AGENT_EDIT_LABELS.get(field, "Значение")
    await finish_prompt(
        m,
        state,
        f"✅ Настройка сохранена\n\n{label} — записано новое значение.",
        kb([]),
    )


@router.callback_query(F.data.startswith("agent:delete:"))
async def agent_delete_confirm(c):
    if not await check_cb(c):
        return
    aid = int(c.data.split(":")[2])
    async with SessionFactory() as db:
        a = await db.get(AIAgent, aid)
        if not a:
            await c.answer("Агент не найден", show_alert=True)
            return
        assigned = len((await db.scalars(select(Account).where(Account.ai_agent_id == aid))).all())
    await edit(
        c,
        f"🗑 Удалить агента?\n\n"
        f"«{a.name}» будет удалён. Аккаунты ({assigned}) останутся без агента, "
        "их ИИ выключится.",
        kb(
            [
                [("✅ Да, удалить", f"agent:deleteconfirm:{aid}")],
            ]
        ),
        cancel_to=f"agent:view:{aid}",
    )


@router.callback_query(F.data.startswith("agent:deleteconfirm:"))
async def agent_delete(c):
    if not await check_cb(c):
        return
    aid = int(c.data.split(":")[2])
    async with SessionFactory() as db:
        a = await db.get(AIAgent, aid)
        if not a:
            await c.answer("Агент не найден", show_alert=True)
            return
        was = a.is_default
        for acc in (await db.scalars(select(Account).where(Account.ai_agent_id == aid))).all():
            acc.ai_agent_id = None
            acc.ai_enabled = False
        await db.delete(a)
        await db.flush()
        if was:
            replacement = await db.scalar(
                select(AIAgent).where(AIAgent.enabled.is_(True)).order_by(AIAgent.id)
            )
            if replacement:
                replacement.is_default = True
        await db.commit()
    await c.answer("Агент удалён.")
    await agents_cb(c)
