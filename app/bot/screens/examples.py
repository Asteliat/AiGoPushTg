"""Example incoming messages and preferred replies."""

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
from app.bot.core import (
    page_buttons,
    panel_key,
    pop_previous_screen,
    previous_screen,
    reply_screen,
    router,
)
from app.bot.navigation import cancel_return_for
from app.storage.db import SessionFactory
from app.storage.models import Account
from app.storage.models import Example
from app.storage.models import Persona
from aiogram import F
from aiogram.fsm.context import FSMContext
from sqlalchemy import func, select


@router.message(F.text.in_({"🧩 Примеры", "💡 Примеры"}))
async def examples(m):
    if not await check_msg(m):
        return
    await example_screen(m)


async def _library(aid: int | None = None, page: int = 0):
    where = Example.account_id == aid if aid else Example.account_id.is_(None)
    async with SessionFactory() as db:
        account = await db.get(Account, aid) if aid else None
        if aid and not account:
            return None
        count = await db.scalar(select(func.count()).select_from(Example).where(where))
        pages = max(1, (count + 11) // 12)
        page = max(0, min(page, pages - 1))
        entries = (
            await db.scalars(
                select(Example).where(where).order_by(Example.id.desc()).offset(page * 12).limit(12)
            )
        ).all()
        names = {p.id: p.name for p in (await db.scalars(select(Persona))).all()} if not aid else {}
    title = f"💡 Примеры · {account.display_name}" if aid else "💡 Примеры"
    text = f"{title}\n\nЗаписей: {count} · страница {page + 1} из {pages}\n"
    text += (
        "Эти ответы относятся только к выбранному аккаунту."
        if aid
        else "Здесь собраны общие примеры и примеры персон. Для одного аккаунта откройте «Обучение» в его карточке."
    )
    rows = []
    for ex in entries:
        scope = "" if aid else names.get(ex.persona_id, "Общий")[:14] + " · "
        excerpt = " ".join(ex.incoming_text.split())[:24]
        rows.append([(f"#{ex.id} · {scope}{excerpt}", f"example:view:{ex.id}")])
    route = f"example:account:{aid}" if aid else "example:menu"
    rows.extend(page_buttons(route, page, pages))
    if aid:
        rows.append([("➕ Добавить для аккаунта", f"example:addacc:{aid}")])
        rows.append([("💡 Общая библиотека", "example:menu")])
    else:
        rows.append([("➕ Добавить общий пример", "example:add:0")])
    return text, kb(rows)


async def example_screen(m):
    await reply_screen(m, "example:menu", *await _library())


@router.callback_query(F.data == "example:menu")
@router.callback_query(F.data.startswith("example:menu:"))
async def example_menu(c):
    if not await check_cb(c):
        return
    parts = c.data.split(":")
    page = int(parts[2]) if len(parts) > 2 else 0
    await edit(c, *await _library(page=page))


@router.callback_query(F.data.startswith("example:account:"))
async def account_examples(c):
    if not await check_cb(c):
        return
    parts = c.data.split(":")
    aid = int(parts[2])
    result = await _library(aid, int(parts[3]) if len(parts) > 3 else 0)
    if not result:
        await c.answer("Аккаунт не найден", show_alert=True)
        return
    await edit(c, *result)


@router.callback_query(F.data.startswith("example:addacc:"))
async def account_example_add(c, state: FSMContext):
    if not await check_cb(c):
        return
    aid = int(c.data.split(":")[2])
    async with SessionFactory() as db:
        if not await db.get(Account, aid):
            await c.answer("Аккаунт не найден", show_alert=True)
            return
    await state.clear()
    await state.update_data(
        example_pid=0,
        example_account_id=aid,
        ui_chat_id=c.message.chat.id,
        ui_message_id=c.message.message_id,
        return_callback=cancel_return_for(c.data),
    )
    await state.set_state(Flow.example_incoming)
    await edit(
        c,
        "Добавление примера для конкретного аккаунта. Отправьте входящее сообщение без личных данных.",
        CANCEL,
    )


@router.callback_query(F.data.startswith("example:add:"))
async def example_add(c, state):
    if not await check_cb(c):
        return
    pid = int(c.data.split(":")[2])
    async with SessionFactory() as db:
        if pid and not await db.get(Persona, pid):
            await c.answer("Персона не найдена", show_alert=True)
            return
    await state.clear()
    await state.update_data(
        example_pid=pid,
        example_account_id=None,
        ui_chat_id=c.message.chat.id,
        ui_message_id=c.message.message_id,
        return_callback=cancel_return_for(c.data),
    )
    await state.set_state(Flow.example_incoming)
    await edit(
        c,
        "Введите входящее сообщение для примера. Удалите личные данные и сохраняйте только разрешённый текст.",
        CANCEL,
    )


@router.message(Flow.example_incoming)
async def example_incoming(m, state):
    if not await check_msg(m) or not await private(m):
        return
    v = (m.text or "").strip()
    if not v or len(v) > 3500:
        await prompt_message(m, state, "Введите текст до 3500 символов.")
        return
    await delete_msg(m)
    await state.update_data(example_incoming=v)
    await state.set_state(Flow.example_reply)
    await prompt_message(m, state, "Введите предпочтительный ответ.")


@router.message(Flow.example_reply)
async def example_reply(m, state):
    if not await check_msg(m) or not await private(m):
        return
    v = (m.text or "").strip()
    if not v or len(v) > 3500:
        await prompt_message(m, state, "Введите ответ до 3500 символов.")
        return
    d = await state.get_data()
    async with SessionFactory() as db:
        e = Example(
            account_id=d.get("example_account_id"),
            persona_id=d["example_pid"] or None,
            title="Добавлено через бот",
            incoming_text=d["example_incoming"],
            preferred_reply=v,
            consent_confirmed=True,
        )
        db.add(e)
        await db.commit()
    scope = (
        "аккаунта"
        if d.get("example_account_id")
        else "персоны"
        if d.get("example_pid")
        else "из общей библиотеки"
    )
    await finish_prompt(m, state, f"✅ Пример {scope} сохранён.", kb([]))


@router.callback_query(F.data.startswith("example:view:"))
async def example_view(c, example_id: int | None = None):
    if not await check_cb(c):
        return
    eid = example_id if example_id is not None else int(c.data.split(":")[2])
    async with SessionFactory() as db:
        e = await db.get(Example, eid)
        p = await db.get(Persona, e.persona_id) if e and e.persona_id else None
    if not e:
        await c.answer("Пример не найден", show_alert=True)
        return
    if e.account_id:
        scope = f"Аккаунт #{e.account_id}"
    elif e.persona_id:
        scope = p.name if p else "Персона"
    else:
        scope = "Общий"
    await edit(
        c,
        f"💡 Пример #{eid} · {scope}\n\nВходящее:\n{e.incoming_text[:1500]}\n\nОтвет:\n{e.preferred_reply[:1500]}",
        kb(
            [
                [("🗑 Удалить", f"example:delete:{eid}")],
            ]
        ),
    )


@router.callback_query(F.data.startswith("example:delete:"))
async def example_delete_confirm(c):
    if not await check_cb(c):
        return
    eid = int(c.data.split(":")[2])
    await edit(
        c,
        f"🗑 Удалить пример #{eid}?\n\nВходящее сообщение и ответ будут удалены.",
        kb([[("Да, удалить пример", f"example:deleteconfirm:{eid}")]]),
        cancel_to=f"example:view:{eid}",
    )


@router.callback_query(F.data.startswith("example:deleteconfirm:"))
async def example_delete(c):
    if not await check_cb(c):
        return
    eid = int(c.data.split(":")[2])
    async with SessionFactory() as db:
        example = await db.get(Example, eid)
        if not example:
            await c.answer("Пример уже удалён.", show_alert=True)
            return
        aid = example.account_id
        await db.delete(example)
        await db.commit()
    target = f"example:account:{aid}" if aid else "example:menu"
    key = panel_key(c)
    pop_previous_screen(key)  # leave the confirmation
    parent = previous_screen(key)
    if parent and parent[0].startswith(target + ":"):
        target = parent[0]
    render = account_examples if aid else example_menu
    await render(c.model_copy(update={"data": target}))
