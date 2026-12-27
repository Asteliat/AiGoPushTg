"""Shared router, keyboards, access checks and input helpers."""

from __future__ import annotations

from app.services.ai_responses import global_ai_enabled
from app.services.challenge_monitor import ChallengeMode
from app.services.challenge_settings import read_challenge_mode
from app.settings import get_settings
from app.storage.db import SessionFactory
from app.storage.models import AIAgent
from app.storage.models import Account
from app.storage.models import AppSetting
from app.telegram_gateway import management as telegram_management
from app.telegram_gateway.joining import run_join_with_floodwait
from aiogram import Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State
from aiogram.fsm.state import StatesGroup
from aiogram.types import CallbackQuery
from aiogram.types import ErrorEvent
from aiogram.types import InlineKeyboardButton
from aiogram.types import InlineKeyboardMarkup
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from sqlalchemy import select
import asyncio
import logging

router = Router()


@router.errors()
async def handle_unexpected_update_error(event: ErrorEvent):
    error = event.exception
    callback = event.update.callback_query
    if callback:
        try:
            await callback.answer(
                "Не удалось выполнить действие. Попробуйте ещё раз.", show_alert=True
            )
        except Exception:
            pass
    logging.error(
        "Unhandled Telegram update error: %s",
        error,
        exc_info=(type(error), error, error.__traceback__),
    )
    return True


cfg = get_settings()

_CHALLENGE_MODE_LABELS = {
    ChallengeMode.AUTO: "авто",
    ChallengeMode.NOTIFY: "только уведомления",
    ChallengeMode.OFF: "выключены",
}
LOGIN_TASKS: dict[int, asyncio.Task] = {}
CHAT_CANDIDATES: dict[tuple[int, int], list[dict]] = {}
CHANNEL_CANDIDATES: dict[tuple[int, int], list[dict]] = {}
CHANNEL_PENDING_JOIN: dict[tuple[int, int], dict] = {}
CHAT_PENDING_JOIN: dict[tuple[int, int], dict] = {}
ACCOUNT_JOIN_LOCKS: dict[int, asyncio.Lock] = {}


async def get_join_floodwait_mode() -> str:
    async with SessionFactory() as db:
        setting = await db.get(AppSetting, "join_floodwait_mode")
    return setting.value if setting and setting.value in {"wait", "stop"} else "wait"


async def perform_join_request(aid: int, client, request, on_wait):
    """Serialize joins per account and apply the configured Telegram FloodWait policy."""
    lock = ACCOUNT_JOIN_LOCKS.setdefault(aid, asyncio.Lock())
    async with lock:
        client.flood_sleep_threshold = 0
        mode = await get_join_floodwait_mode()
        return await run_join_with_floodwait(lambda: client(request), mode=mode, on_wait=on_wait)


@asynccontextmanager
async def isolated_telegram_client(account):
    """Reuse the shared isolated-session manager and its cross-process account lock."""
    async with telegram_management.isolated_account_client(int(account.id)) as (_account, client):
        yield client


class Flow(StatesGroup):
    draft_edit = State()
    agent_name = State()
    agent_url = State()
    agent_key = State()
    agent_model = State()
    agent_timeout = State()
    agent_edit = State()
    persona_name = State()
    persona_style = State()
    example_incoming = State()
    example_reply = State()
    proxy_host = State()
    proxy_port = State()
    proxy_username = State()
    proxy_password = State()
    learning_prompt_edit = State()
    persona_override = State()
    runtime_value = State()
    channel_setting_value = State()
    log_chat_id = State()
    chat_search_query = State()
    chat_join_link = State()
    channel_search_query = State()
    trigger_terms = State()
    trigger_response = State()
    trigger_cooldown = State()
    trigger_message_cooldown = State()
    trigger_edit_value = State()
    manual_message_target = State()
    manual_message_text = State()
    manual_message_confirm = State()
    simulation_text = State()
    management_input = State()
    management_photo = State()
    management_story = State()


def admin(uid):
    return uid is not None and uid in cfg.admin_id_set


def kb(rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
        ]
    )


NAV_HOME = "nav:home"
NAV_BACK = "nav:back"
NAV_CANCEL = "nav:cancel"
HOME_LABEL = "🏠 Меню"
HISTORY_LIMIT = 24

# Keep open panels independent, including two /start messages in the same chat.
# Losing this in-memory history must always leave a usable home button.
PanelKey = tuple[int, int] | int
ScreenEntry = tuple[str, str]


@dataclass
class History:
    stack: list[ScreenEntry] = field(default_factory=list)
    anchored: bool = False


_NAV_STATE: OrderedDict[PanelKey, History] = OrderedDict()
MAX_PANELS = 256


def panel_key(c) -> PanelKey | None:
    message = getattr(c, "message", None)
    if message and getattr(message, "chat", None):
        return message.chat.id, message.message_id
    user = getattr(c, "from_user", None)
    return user.id if user else None


def screen_title(text: str) -> str:
    """First line of a screen, used as the label of the back button."""
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line if len(line) <= 26 else line[:25] + "…"
    return ""


def _screen_group(data: str) -> str:
    """Paging a list or cycling cards replaces the current entry."""
    if data.startswith("draft:"):
        return ":".join(data.split(":")[:2])
    if data.startswith("example:menu:"):
        return "example:menu"
    if data.startswith("acc:list:"):
        return "acc:list"
    if data.startswith(
        (
            "example:account:",
            "acc:status:",
            "chat:account:",
            "channel:account:",
            "chat:page:",
            "channel:page:",
            "diag:journal:",
            "diag:chats:",
            "diag:channels:",
        )
    ):
        return ":".join(data.split(":")[:3])
    if data.startswith("acc:view:"):
        return "acc:view"
    return data


def remember_screen(key: PanelKey | None, callback_data: str | None, text: str) -> None:
    from app.bot.navigation import resolve_screen

    if key is None:
        return
    if not callback_data or resolve_screen(callback_data) is None:
        mark_anchored(key)
        return
    history = _NAV_STATE.setdefault(key, History())
    _NAV_STATE.move_to_end(key)
    if len(_NAV_STATE) > MAX_PANELS:
        _NAV_STATE.popitem(last=False)
    stack = history.stack
    group = _screen_group(callback_data)
    for index, (data, _) in enumerate(stack):
        if _screen_group(data) == group:
            del stack[index:]
            break
    stack.append((callback_data, screen_title(text)))
    del stack[:-HISTORY_LIMIT]
    history.anchored = False


def mark_anchored(key: PanelKey | None) -> None:
    """An input, confirmation or result is a temporary view of the last screen."""
    if key in _NAV_STATE:
        _NAV_STATE[key].anchored = True


def previous_screen(key: PanelKey | None) -> ScreenEntry | None:
    history = _NAV_STATE.get(key)
    if not history:
        return None
    index = -1 if history.anchored else -2
    return history.stack[index] if len(history.stack) >= abs(index) else None


def input_origin(key: PanelKey | None, fallback: str | None) -> str | None:
    """Keep the exact list page, or use the saved route after a process restart."""
    history = _NAV_STATE.get(key)
    if history and history.anchored and fallback:
        current = history.stack[-1][0]
        if _screen_group(current) == _screen_group(fallback):
            return current
    return fallback


def pop_previous_screen(key: PanelKey | None) -> ScreenEntry | None:
    previous = previous_screen(key)
    if previous:
        history = _NAV_STATE[key]
        if not history.anchored:
            history.stack.pop()
        history.anchored = False
    return previous


def reset_history(key: PanelKey | None) -> None:
    _NAV_STATE.pop(key, None)


def nav_row(key: PanelKey | None, *, cancel_to: str | None = None) -> list[InlineKeyboardButton]:
    row = []
    previous = previous_screen(key)
    if cancel_to:
        row.append(InlineKeyboardButton(text="❌ Отмена", callback_data=cancel_to))
    elif previous:
        row.append(InlineKeyboardButton(text=f"◀️ {previous[1] or 'Назад'}", callback_data=NAV_BACK))
    row.append(InlineKeyboardButton(text=HOME_LABEL, callback_data=NAV_HOME))
    return row


def with_nav(keyboard, key: PanelKey | None, *, cancel_to: str | None = None):
    """One footer per screen. Active input steps keep their own cancel button."""
    if keyboard is MAIN or any(
        button.callback_data == NAV_CANCEL for row in keyboard.inline_keyboard for button in row
    ):
        return keyboard
    previous = previous_screen(key)
    skip = {NAV_HOME, NAV_BACK}
    if previous:
        skip.add(previous[0])
    if cancel_to:
        skip.add(cancel_to)
    rows = [
        [button for button in row if button.callback_data not in skip]
        for row in keyboard.inline_keyboard
    ]
    return InlineKeyboardMarkup(
        inline_keyboard=[row for row in rows if row] + [nav_row(key, cancel_to=cancel_to)]
    )


def _panel_keyboard(key, text, keyboard, screen, cancel_to=None):
    if keyboard is MAIN:
        reset_history(key)
        return keyboard
    remember_screen(key, screen, text)
    return with_nav(keyboard, key, cancel_to=cancel_to)


def page_buttons(route: str, page: int, pages: int):
    buttons = []
    if page > 0:
        buttons.append(("‹ Предыдущая", f"{route}:{page - 1}"))
    if page + 1 < pages:
        buttons.append(("Следующая ›", f"{route}:{page + 1}"))
    return [buttons] if buttons else []


MAIN = kb(
    [
        [("📊 Аналитика", "stats:7:total:0"), ("🩺 Система", "ops:status")],
        [("👤 Аккаунты", "acc:list"), ("🤖 ИИ-агенты", "agent:menu")],
        [("🎭 Персоны", "persona:menu"), ("💡 Примеры", "example:menu")],
        [("📥 Черновики", "draft:list:0:all:0")],
        [("🧰 Инструменты", "tool:menu"), ("⚙️ Настройки", "nav:settings")],
    ]
)
CANCEL = kb([[("❌ Отмена", NAV_CANCEL)]])


async def home_text():
    async with SessionFactory() as db:
        accounts = list((await db.scalars(select(Account).order_by(Account.id))).all())
        agents = list((await db.scalars(select(AIAgent))).all())
        ai_on = await global_ai_enabled(db)
    training = sum(
        not a.manual_pause and a.learning_status in {"training", "stopping"} for a in accounts
    )
    paused = sum(a.manual_pause for a in accounts)
    checks = _CHALLENGE_MODE_LABELS[await read_challenge_mode()]
    return (
        "🧭 AiGoPushTg · Главное меню\n\n"
        f"👤 аккаунтов: {len(accounts)} · ⏸ пауза: {paused} · 🧠 обучение: {training}\n"
        f"🤖 агентов: {len(agents)} · ИИ: {'включён' if ai_on else 'выключен'}\n"
        f"🛡 проверки: {checks}\n\n"
        "Для одного аккаунта откройте «Аккаунты». Общие правила ответов и логи — в «Настройках»."
    )


async def _edit_message(bot, data, text, keyboard):
    chat_id, message_id = data.get("ui_chat_id"), data.get("ui_message_id")
    if not chat_id or not message_id:
        return False
    try:
        await bot.edit_message_text(
            text, chat_id=chat_id, message_id=message_id, reply_markup=keyboard
        )
        return True
    except Exception as exc:
        return "message is not modified" in str(exc).lower()


async def edit_anchor(bot, data, text, keyboard, *, screen=None):
    key = data.get("ui_chat_id"), data.get("ui_message_id")
    keyboard = _panel_keyboard(key, text, keyboard, screen)
    return await _edit_message(bot, data, text, keyboard)


async def prompt_message(m, state, text, keyboard=CANCEL):
    data = await state.get_data()
    await delete_msg(m)
    if not await edit_anchor(m.bot, data, text, keyboard):
        await m.answer(text, reply_markup=keyboard)


async def finish_prompt(m, state, text, keyboard=MAIN, *, keep_selection=False):
    data = await state.get_data()
    await delete_msg(m)
    await state.clear()
    if keep_selection:
        await retain_selection(state, data)
    key = data.get("ui_chat_id"), data.get("ui_message_id")
    keyboard = _panel_keyboard(key, text, keyboard, None)
    if not await _edit_message(m.bot, data, text, keyboard):
        sent = await m.answer(text, reply_markup=keyboard)
        if key in _NAV_STATE:
            _NAV_STATE[(sent.chat.id, sent.message_id)] = _NAV_STATE.pop(key)


async def retain_selection(state, data):
    """Keep the profile selection and its panel ID, never submitted input values."""
    ids = data.get("management_account_ids")
    if ids:
        await state.update_data(
            management_account_ids=ids,
            account_settings_selected_ids=ids,
            profile_message_id=data.get("profile_message_id"),
        )


async def finish_prompt_keep_state(m, state, text, keyboard=MAIN):
    await finish_prompt(m, state, text, keyboard, keep_selection=True)


async def reply_screen(m, screen, text, keyboard):
    """Legacy text shortcuts open a new panel with the same navigation as /start."""
    sent = await m.answer(text, reply_markup=with_nav(keyboard, None))
    remember_screen((sent.chat.id, sent.message_id), screen, text)


async def check_msg(m):
    if m.chat.type != "private":
        return False
    if not admin(m.from_user.id if m.from_user else None):
        await m.answer("Доступ закрыт. Проверьте ADMIN_IDS.")
        return False
    return True


async def check_cb(c):
    if not c.message or c.message.chat.type != "private":
        await c.answer("Откройте личный чат с ботом.", show_alert=True)
        return False
    if not admin(c.from_user.id):
        await c.answer("Доступ закрыт", show_alert=True)
        return False
    return True


async def private(m):
    if m.chat.type != "private":
        await m.answer("Это действие доступно только в личном чате с ботом.")
        return False
    return True


async def delete_msg(m):
    try:
        await m.delete()
    except Exception:
        pass


async def show_home(m):
    await m.answer(await home_text(), reply_markup=MAIN)


async def edit(c, text, keyboard, *, answer_callback=True, screen=None, cancel_to=None):
    keyboard = _panel_keyboard(
        panel_key(c), text, keyboard, screen or getattr(c, "data", None), cancel_to
    )
    if answer_callback:
        # Acknowledge immediately so slow Telegram edits never leave the spinner running.
        try:
            await c.answer()
        except Exception:
            pass
    if c.message:
        try:
            await c.message.edit_text(text, reply_markup=keyboard)
        except Exception as exc:
            if "message is not modified" not in str(exc).lower():
                try:
                    sent = await c.message.answer(text, reply_markup=keyboard)
                    key = panel_key(c)
                    if key in _NAV_STATE:
                        _NAV_STATE[(sent.chat.id, sent.message_id)] = _NAV_STATE.pop(key)
                except Exception:
                    pass


def back_home():
    return kb([[(HOME_LABEL, NAV_HOME)]])


async def management_prompt(
    c: CallbackQuery, state: FSMContext, action: str, aid: int, prompt: str
):
    previous = await state.get_data()
    selected_ids = previous.get("management_account_ids") or [aid]
    await state.clear()
    await state.update_data(
        management_action=action,
        management_account_id=aid,
        management_account_ids=[int(value) for value in selected_ids],
        profile_message_id=c.message.message_id,
        ui_chat_id=c.message.chat.id,
        ui_message_id=c.message.message_id,
        return_callback="tool:account-settings:menu",
    )
    await state.set_state(Flow.management_input)
    await edit(c, prompt + "\n\nОтмена — кнопкой ниже.", CANCEL)
