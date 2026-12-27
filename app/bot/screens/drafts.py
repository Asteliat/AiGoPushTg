"""Private operator inbox. Callbacks change queue state, never contact a target peer."""
from __future__ import annotations

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select

from app.bot.core import (
    CANCEL, Flow, check_cb, check_msg, edit, finish_prompt, kb, page_buttons, prompt_message, router,
)
from app.services.drafts import DraftError, act_on_draft, get_draft, list_drafts, valid_text
from app.storage.db import SessionFactory
from app.storage.models import Account

HOME = "draft:list:0:all:0"
KINDS = {"all": "Все", "chat": "Чаты", "trigger": "Триггеры", "channel": "Каналы"}
STATUS = {
    "pending": "💬 На проверке",
    "queued": "⏳ В очереди на отправку",
    "regenerating": "✨ В очереди на генерацию",
    "sending": "📤 Отправляется",
    "uncertain": "⚠️ Результат неизвестен",
}
PAGE_SIZE = 8
CHUNK_SIZE = 2700


@router.callback_query(F.data.regexp(r"^draft:list:[0-9]+:(all|chat|trigger|channel):[0-9]+$"))
async def inbox(c: CallbackQuery, state: FSMContext):
    if not await check_cb(c):
        return
    await state.clear()
    _, _, aid, kind, page = c.data.split(":")
    async with SessionFactory() as db:
        result = await list_drafts(
            db, account_id=int(aid) or None, kind=None if kind == "all" else kind,
            page=int(page), page_size=PAGE_SIZE,
        )
        account = await db.get(Account, int(aid)) if aid != "0" else None
    scope = "Все аккаунты" if aid == "0" else f"#{aid} · {account.display_name if account else 'удалён'}"
    counts = result["counts"]
    counts["all"] = sum(counts.values())
    page = result["page"]
    pages = max(1, (result["total"] + PAGE_SIZE - 1) // PAGE_SIZE)
    text = (
        f"📥 Черновики · {scope}\n{KINDS[kind]} · {result['total']} · стр. {page + 1}/{pages}\n\n"
        "Чаты и триггеры хранятся до 24 ч, комментарии — до часа с момента публикации поста. "
        "Ответ уходит только после вашего подтверждения."
    )
    if not result["items"]:
        text += "\n\nЗдесь пока пусто. Новые ответы ИИ в ручном режиме появятся автоматически."
    rows = [[("👤 Выбрать аккаунт", f"draft:accounts:{kind}:0")]]
    buttons = [
        (f"{'🔄 ' if kind == key else ''}{label} {counts[key]}", f"draft:list:{aid}:{key}:{page if kind == key else 0}")
        for key, label in KINDS.items()
    ]
    rows.extend([buttons[:2], buttons[2:]])
    for item in result["items"]:
        snippet = " ".join(item["source"].split())[:36] or "Проверьте чат"
        label = f"{STATUS[item['status']].split()[0]} #{item['account_id']} · {KINDS[item['kind']]} · {snippet}"
        rows.append([(label, f"draft:view:{item['id']}")])
    rows.extend(page_buttons(f"draft:list:{aid}:{kind}", page, pages))
    await edit(c, text, kb(rows))


@router.callback_query(F.data.regexp(r"^draft:accounts:(all|chat|trigger|channel):[0-9]+$"))
async def accounts(c: CallbackQuery):
    if not await check_cb(c):
        return
    _, _, kind, number = c.data.split(":")
    page = int(number)
    async with SessionFactory() as db:
        items = (await db.scalars(select(Account).order_by(Account.id).offset(
            page * PAGE_SIZE
        ).limit(PAGE_SIZE + 1))).all()
    rows = [[("Все аккаунты", f"draft:list:0:{kind}:0")]]
    for item in items[:PAGE_SIZE]:
        rows.append([(f"#{item.id} · {item.display_name[:45]}", f"draft:list:{item.id}:{kind}:0")])
    rows.extend(page_buttons(f"draft:accounts:{kind}", page, page + 1 + int(len(items) > PAGE_SIZE)))
    await edit(c, "📥 Черновики · Выберите аккаунт", kb(rows))


def _card(item, page=0):
    if not item:
        return "Черновик закрыт или срок истёк.", kb([[("📥 К списку", HOME)]])
    did, version = item["id"], item["version"]
    token = f"{did}:{version}"
    status = item["status"]
    answer = item["text"]
    pages = max(1, (len(answer) + CHUNK_SIZE - 1) // CHUNK_SIZE)
    page = min(page, pages - 1)
    expires = item["expires_at"][:16].replace("T", " ")
    text = (
        f"📥 Черновик #{did} · {KINDS[item['kind']]} · версия {version}\n"
        f"{STATUS[status]} · до {expires} UTC\n"
        f"Аккаунт #{item['account_id']} → чат {item['peer_id']}"
    )
    if item["reply_to"]:
        text += f" · ответ на #{item['reply_to']}"
    if item["error"]:
        text += f"\n\n{item['error']}"
    if item["source"]:
        snippet = item["source"][:550] + ("…" if len(item["source"]) > 550 else "")
        text += f"\n\nВходящее · {item['chat_id']} / {item['message_id']}\n{snippet}"
    if answer:
        text += f"\n\nОтвет · {page + 1}/{pages}\n{answer[page * CHUNK_SIZE:(page + 1) * CHUNK_SIZE]}"
    rows = page_buttons(f"draft:view:{token}", page, pages)
    if status == "pending":
        if page == pages - 1 and valid_text(answer):
            rows.append([("✅ Подтвердить отправку", f"draft:approve:{token}")])
        elif not valid_text(answer):
            text += "\n\nПеред отправкой сократите ответ до 4096 символов."
        rows.append([("✏️ Изменить", f"draft:edit:{token}"), ("✨ Заново", f"draft:regenerate:{token}")])
        rows.append([("❌ Отклонить", f"draft:reject:{token}")])
    elif status == "uncertain":
        rows.append([("Закрыть без повтора", f"draft:reject:{token}")])
    rows.append([("🔄 Обновить", f"draft:view:{did}")])
    return text, kb(rows)


@router.callback_query(F.data.regexp(r"^draft:view:[0-9]+(:[0-9]+:[0-9]+)?$"))
async def view(c: CallbackQuery, state: FSMContext):
    if not await check_cb(c):
        return
    await state.clear()
    _, _, did, *cursor = c.data.split(":")
    async with SessionFactory() as db:
        item = await get_draft(db, int(did))
    page = int(cursor[1]) if cursor and item and item["version"] == int(cursor[0]) else 0
    await edit(c, *_card(item, page))


@router.callback_query(F.data.regexp(r"^draft:(approve|reject|regenerate|edit):[0-9]+:[0-9]+$"))
async def action(c: CallbackQuery, state: FSMContext):
    if not await check_cb(c):
        return
    _, operation, did, version = c.data.split(":")
    screen = f"draft:view:{did}"
    await state.clear()
    try:
        async with SessionFactory() as db:
            if operation == "edit":
                item = await get_draft(db, int(did))
                if not item or item["status"] != "pending" or item["version"] != int(version):
                    raise DraftError("Откройте актуальную версию черновика.")
            else:
                await act_on_draft(db, int(did), action=operation, version=int(version))
                item = await get_draft(db, int(did))
    except DraftError as exc:
        await edit(c, str(exc), kb([[("🔄 Обновить", screen), ("📥 К списку", HOME)]]))
        return
    if operation == "edit":
        await state.update_data(
            ui_chat_id=c.message.chat.id, ui_message_id=c.message.message_id, return_callback=screen,
            draft_id=int(did), draft_version=int(version),
        )
        await state.set_state(Flow.draft_edit)
        await edit(c, f"✏️ Черновик #{did}\n\nВведите новый текст целиком, до 4096 символов. "
                   "Бот попробует удалить ввод. Перед отправкой потребуется подтверждение.", CANCEL)
    else:
        await edit(c, *_card(item), screen=screen)


@router.message(Flow.draft_edit)
async def edited(m: Message, state: FSMContext):
    if not await check_msg(m):
        return
    data = await state.get_data()
    if not valid_text(m.text):
        await prompt_message(m, state, "Введите текст от 1 до 4096 символов.")
        return
    try:
        async with SessionFactory() as db:
            did = data["draft_id"]
            await act_on_draft(db, did, action="edit", version=data["draft_version"], text=m.text)
            item = await get_draft(db, did)
    except (DraftError, KeyError):
        await finish_prompt(m, state, "Черновик изменился. Откройте его заново.", kb([[("📥 К списку", HOME)]]))
        return
    await finish_prompt(m, state, *_card(item))
