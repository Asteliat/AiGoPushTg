"""Manual message preview and confirmation flow."""

from __future__ import annotations

import secrets
from time import monotonic

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.bot.core import (
    CANCEL,
    Flow,
    check_cb,
    check_msg,
    delete_msg,
    edit,
    edit_anchor,
    kb,
    private,
    prompt_message,
    router,
)
from app.storage.db import SessionFactory
from app.storage.models import Account
from app.telegram_gateway import management as telegram_management

_CONFIRMATION_TTL_SECONDS = 15 * 60


@router.callback_query(F.data.regexp(r"^acc:sendmessage:[0-9]+$"))
async def acc_send_message_start(c: CallbackQuery, state: FSMContext):
    if not await check_cb(c):
        return
    aid = int(c.data.split(":")[2])
    async with SessionFactory() as db:
        account = await db.get(Account, aid)
    if not account or not account.enabled:
        await c.answer("Аккаунт не найден или выключен.", show_alert=True)
        return
    await state.clear()
    await state.update_data(
        manual_message_account_id=aid,
        ui_chat_id=c.message.chat.id,
        ui_message_id=c.message.message_id,
        return_callback=f"acc:view:{aid}",
    )
    await state.set_state(Flow.manual_message_target)
    await edit(
        c,
        f"✉️ Ручная отправка · {account.display_name}\n\n"
        "Укажите один чат для отправки: @username, ссылку https://t.me/username или ID чата.\n"
        "Ссылки-приглашения не поддерживаются. Каналы для публикаций исключены.",
        CANCEL,
    )


@router.message(Flow.manual_message_target)
async def manual_message_target_received(m: Message, state: FSMContext):
    if not await check_msg(m) or not await private(m):
        return
    data = await state.get_data()
    target = (m.text or "").strip()
    await delete_msg(m)
    if not target or len(target) > 256:
        await prompt_message(
            m, state, "Укажите @username, ссылку t.me или ID чата (до 256 символов)."
        )
        return
    try:
        preview = await telegram_management.preview_message_target(
            int(data["manual_message_account_id"]), target
        )
    except Exception as exc:
        await prompt_message(
            m,
            state,
            f"Не удалось найти чат: {type(exc).__name__}: {str(exc)[:220]}\n\n"
            "Проверьте username, ссылку или ID и отправьте ещё раз.",
        )
        return
    await state.update_data(manual_message_target=target, manual_message_peer=preview)
    await state.set_state(Flow.manual_message_text)
    await prompt_message(
        m,
        state,
        f"Чат найден: {preview['title']} · {preview['kind']}\n"
        f"ID: {preview['peer_id']}\n\n"
        "Теперь отправьте текст сообщения (до 4096 символов). Оно будет отправлено только после вашего подтверждения.",
    )


@router.message(Flow.manual_message_text)
async def manual_message_text_received(m: Message, state: FSMContext):
    if not await check_msg(m) or not await private(m):
        return
    data = await state.get_data()
    message_text = (m.text or "").strip()
    if not message_text or len(message_text) > 4096:
        await prompt_message(
            m,
            state,
            "Текст должен содержать от 1 до 4096 символов. Отправьте исправленный вариант.",
        )
        return
    preview = data.get("manual_message_peer")
    if not preview or not preview.get("peer_id"):
        await state.set_state(Flow.manual_message_target)
        await prompt_message(m, state, "Выберите адресата заново.")
        return
    aid = data["manual_message_account_id"]
    confirmation = f"acc:sendmessage:confirm:{aid}:{secrets.token_urlsafe(12)}"
    keyboard = kb(
        [
            [("✅ Отправить сейчас", confirmation)],
            [("❌ Отмена", "nav:cancel")],
        ]
    )
    header = (
        "📨 Подтвердите отправку в течение 15 минут\n\n"
        f"Аккаунт: #{aid}\n"
        f"Чат: {preview['title']} · {preview['kind']}\n"
        f"ID: {preview['peer_id']}\n\n"
    )
    text = header + message_text
    sent = None
    if len(text) > 4096:
        # Quote a bot-owned copy so an edit of the operator's original message
        # cannot change the visible text of this already prepared draft.
        body = await m.answer(message_text)
        sent = await body.reply(
            header + "Подтвердите отправку сообщения выше.", reply_markup=keyboard
        )
        await delete_msg(m)
    else:
        await delete_msg(m)
        if not await edit_anchor(m.bot, data, text, keyboard):
            sent = await m.answer(text, reply_markup=keyboard)
    await state.update_data(
        manual_message_body=message_text,
        manual_message_confirmation=confirmation,
        manual_message_issued_at=monotonic(),
        ui_chat_id=sent.chat.id if sent else data["ui_chat_id"],
        ui_message_id=sent.message_id if sent else data["ui_message_id"],
    )
    await state.set_state(Flow.manual_message_confirm)


@router.callback_query(F.data.startswith("acc:sendmessage:confirm:"))
async def acc_send_message_confirm(c: CallbackQuery, state: FSMContext):
    if not await check_cb(c):
        return
    data = await state.get_data()
    aid = data.get("manual_message_account_id")
    peer_id = (data.get("manual_message_peer") or {}).get("peer_id")
    if (
        await state.get_state() != Flow.manual_message_confirm.state
        or c.data != data.get("manual_message_confirmation")
        or c.message.chat.id != data.get("ui_chat_id")
        or c.message.message_id != data.get("ui_message_id")
        or not aid
        or not peer_id
        or not data.get("manual_message_body")
        or not data.get("manual_message_target")
    ):
        await c.answer("Предпросмотр отправки истёк. Начните заново.", show_alert=True)
        return
    # The dispatcher serializes FSM updates per operator. Consume the single-use
    # button before the first network call, even on an ambiguous send failure.
    await state.clear()
    issued_at = data.get("manual_message_issued_at")
    if not isinstance(issued_at, (int, float)) or not (
        0 <= monotonic() - issued_at < _CONFIRMATION_TTL_SECONDS
    ):
        await c.answer("Предпросмотр отправки истёк. Начните заново.", show_alert=True)
        return
    await c.answer("Отправляю сообщение…")
    try:
        result = await telegram_management.send_message_to_chat(
            aid,
            data["manual_message_target"],
            data["manual_message_body"],
            expected_peer_id=peer_id,
        )
    except telegram_management.FloodWaitError as exc:
        text = (
            f"⏳ Telegram ограничил отправку. Повторите не раньше чем через {int(exc.seconds)} сек."
        )
    except ValueError as exc:
        text = f"❌ Сообщение не отправлено. {str(exc)[:300]}"
    except Exception as exc:
        text = (
            f"❌ Нет подтверждения отправки ({type(exc).__name__}). "
            "Проверьте чат перед новой попыткой."
        )
    else:
        text = (
            f"✅ Сообщение отправлено.\n\nАккаунт: #{aid}\nЧат: {result['title']}\n"
            f"ID сообщения: {result['message_id']}"
        )
    await edit(
        c,
        text,
        kb([[("✉️ Новое сообщение", f"acc:sendmessage:{aid}")]]),
        answer_callback=False,
    )
