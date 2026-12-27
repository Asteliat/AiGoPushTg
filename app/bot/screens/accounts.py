"""Account list and status filters."""

from __future__ import annotations

from aiogram import F
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select

from app.bot.accounts_info import GROUP_ICONS, account_icon
from app.bot.core import check_cb, check_msg, edit, kb, page_buttons, reply_screen, router
from app.storage.db import SessionFactory
from app.storage.models import Account, ChatBinding


@router.message(F.text == "👤 Аккаунты")
async def accounts(m: Message):
    if not await check_msg(m):
        return
    await accounts_screen(m)


async def accounts_screen(m: Message):
    text, keyboard = await _list_page()
    await reply_screen(m, "acc:list", text, keyboard)


async def _list_page(status: str = "", page: int = 0):
    async with SessionFactory() as db:
        rows = list((await db.scalars(select(Account).order_by(Account.id))).all())
        chat_accounts = set(
            (
                await db.scalars(
                    select(ChatBinding.account_id).where(ChatBinding.enabled.is_(True))
                )
            ).all()
        )
    groups = {name: [] for name in GROUP_ICONS}
    for account in rows:
        groups[_group_of(account, chat_accounts)].append(account)
    selected = groups[status] if status else rows
    route = f"acc:status:{status}" if status else "acc:list"
    pages = max(1, (len(selected) + 11) // 12)
    page = max(0, min(page, pages - 1))
    title = GROUP_ICONS.get(status, "👤 Аккаунты")
    text = f"{title} · {len(selected)}"
    if pages > 1:
        text += f"\nСтраница {page + 1} из {pages}"
    if not selected:
        text += (
            "\n\nВ этой группе пока пусто."
            if status
            else "\n\nПодключите первый аккаунт по QR-коду или через терминал сервера."
        )
    else:
        text += "\n\nОткройте аккаунт, чтобы настроить ответы, чаты и профиль."
    buttons = [
        [(f"{account_icon(a)} #{a.id} · {a.display_name[:30]}", f"acc:view:{a.id}")]
        for a in selected[page * 12 : (page + 1) * 12]
    ]
    buttons.extend(page_buttons(route, page, pages))
    if not status:
        if rows:
            buttons += [
                [
                    (f"🟢 В работе · {len(groups['work'])}", "acc:status:work"),
                    (f"💤 Простой · {len(groups['idle'])}", "acc:status:idle"),
                ],
                [(f"🧠 На обучении · {len(groups['training'])}", "acc:status:training")],
            ]
        buttons.append([("➕ Добавить аккаунт", "acc:add")])
    return text, kb(buttons)


@router.callback_query(F.data == "acc:list")
@router.callback_query(F.data.startswith("acc:list:"))
async def acc_list(c: CallbackQuery):
    if not await check_cb(c):
        return
    suffix = c.data.split(":")[-1]
    text, keyboard = await _list_page(page=int(suffix) if suffix.isdigit() else 0)
    await edit(c, text, keyboard)


@router.callback_query(F.data.startswith("acc:status:"))
async def acc_status(c: CallbackQuery):
    if not await check_cb(c):
        return
    parts = c.data.split(":")
    if parts[2] not in GROUP_ICONS:
        await c.answer("Неизвестная группа", show_alert=True)
        return
    page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
    text, keyboard = await _list_page(parts[2], page)
    await edit(c, text, keyboard)


def _group_of(account: Account, chat_accounts: set[int]) -> str:
    if account.manual_pause:
        return "idle"
    if account.learning_status in {"training", "stopping"}:
        return "training"
    if account.enabled and account.connection_status == "connected" and account.id in chat_accounts:
        return "work"
    return "idle"
