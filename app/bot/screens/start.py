"""Entry point, main menu, universal back button and cancel handling."""

from __future__ import annotations

from aiogram import F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.bot.core import (
    LOGIN_TASKS,
    MAIN,
    input_origin,
    panel_key,
    check_cb,
    check_msg,
    edit,
    home_text,
    kb,
    pop_previous_screen,
    retain_selection,
    router,
    show_home,
)
from app.bot.navigation import resolve_screen, restore_previous_screen


def _login_cleanups():
    """Imported lazily so screen modules register handlers in the documented order."""
    from app.bot.screens.login import cleanup_phone_login, cleanup_qr_login

    return cleanup_phone_login, cleanup_qr_login


async def _abort_login(telegram_id: int) -> None:
    task = LOGIN_TASKS.pop(telegram_id, None)
    if task and not task.done():
        task.cancel()
    cleanup_phone_login, cleanup_qr_login = _login_cleanups()
    await cleanup_phone_login(telegram_id)
    await cleanup_qr_login(telegram_id)


@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    if not await check_msg(m):
        return
    await state.clear()
    await _abort_login(m.from_user.id)
    await show_home(m)


@router.message(F.text.in_({"❌ Отмена", "Отмена"}))
async def cancel(m: Message, state: FSMContext):
    if not await check_msg(m):
        return
    data = await state.get_data()
    previous = input_origin(
        (data.get("ui_chat_id"), data.get("ui_message_id")), data.get("return_callback")
    )
    await state.clear()
    await _abort_login(m.from_user.id)
    if resolve_screen(previous):
        await retain_selection(state, data)
        await m.answer(
            "Действие отменено.",
            reply_markup=kb([[("◀️ Вернуться", previous), ("🏠 Меню", "nav:home")]]),
        )
        return
    await show_home(m)


@router.callback_query(F.data == "nav:home")
async def home_cb(c: CallbackQuery, state: FSMContext):
    if not await check_cb(c):
        return
    await _abort_login(c.from_user.id)
    await state.clear()
    await edit(c, await home_text(), MAIN)


@router.callback_query(F.data == "nav:back")
async def back_cb(c: CallbackQuery, state: FSMContext):
    """Return to the previous screen; the button label shows where it leads."""
    if not await check_cb(c):
        return
    previous = pop_previous_screen(panel_key(c))
    if not previous:
        await home_cb(c, state)
        return
    await _leave_step(c, state, previous[0])


@router.callback_query(F.data == "nav:cancel")
async def cancel_cb(c: CallbackQuery, state: FSMContext):
    if not await check_cb(c):
        return
    data = await state.get_data()
    await _leave_step(c, state, input_origin(panel_key(c), data.get("return_callback")))


async def _leave_step(c, state, destination):
    data = await state.get_data()
    await _abort_login(c.from_user.id)
    await state.clear()
    if destination in {"tool:account-settings", "tool:account-settings:menu"}:
        await retain_selection(state, data)
    if resolve_screen(destination):
        await restore_previous_screen(c, destination, state)
    else:
        await edit(c, await home_text(), MAIN)
