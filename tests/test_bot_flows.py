"""Exercise the real aiogram handlers without calling Telegram or using a live DB."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import EditMessageText
from aiogram.types import CallbackQuery, Chat, Message, User
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.bot import accounts_info, core, screens
from app.bot.core import MAIN, NAV_BACK, NAV_CANCEL, NAV_HOME, router
from app.services import captcha_settings, challenge_settings
from app.storage.db import Base
from app.storage.models import Account, AIAgent, ChannelBinding, Example, Persona


class Panel:
    """Only allow pressing buttons on the current keyboard."""

    def __init__(self):
        self.state = FSMContext(
            storage=MemoryStorage(), key=StorageKey(bot_id=1, user_id=7, chat_id=7)
        )
        self.user = User(id=7, first_name="Test", is_bot=False)
        self.message = Message(
            message_id=42, date=1, chat=Chat(id=7, type="private"), from_user=self.user
        ).as_(self)
        self.keyboard = MAIN
        self.text = ""

    @property
    def buttons(self):
        return {b.callback_data: b.text for row in self.keyboard.inline_keyboard for b in row}

    async def __call__(self, method):
        if isinstance(method, EditMessageText):
            await self.edit_message_text(method.text, reply_markup=method.reply_markup)
        return True

    async def edit_message_text(self, text, reply_markup, **kwargs):
        self.text, self.keyboard = text, reply_markup

    async def press(self, *actions):
        for action in actions:
            assert action in self.buttons, (self.text, self.buttons)
            query = CallbackQuery(
                id="1", from_user=self.user, chat_instance="test", data=action, message=self.message
            ).as_(self)
            self.text = ""
            await router.callback_query.trigger(query, state=self.state)
            self.check_render(action)

    async def enter(self, text):
        message = self.message.model_copy(update={"text": text, "message_id": 43})
        self.text = ""
        await router.message.trigger(
            message, bot=self, state=self.state, raw_state=await self.state.get_state()
        )
        self.check_render("text")

    def check_render(self, action):
        assert self.text, action
        callbacks = [b.callback_data for row in self.keyboard.inline_keyboard for b in row]
        assert len(callbacks) == len(set(callbacks))
        assert all(0 < len(value.encode()) <= 64 for value in callbacks)
        assert NAV_CANCEL in callbacks or callbacks[-1] == NAV_HOME or self.keyboard == MAIN


@pytest.fixture
def panel(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all(
            [
                Account(id=i, display_name=f"Test {i}", telegram_user_id=i, session_path=f"test{i}")
                for i in (1, 2)
            ]
        )
        db.add_all(
            [
                ChannelBinding(account_id=1, id=i, channel_id=-1000 - i, title=f"News {i:02}")
                for i in range(1, 73)
            ]
        )
        db.add_all(
            [
                AIAgent(id=1, name="Demo", channel_reply_probability_override=0),
                Persona(id=1, name="Style"),
                Example(id=1, incoming_text="Hi", preferred_reply="Hello"),
            ]
        )
        db.add_all(
            [
                Example(id=i, account_id=1, incoming_text=f"Hi {i}", preferred_reply="Yes")
                for i in range(2, 16)
            ]
        )
        db.commit()

    @asynccontextmanager
    async def factory():
        with Session(engine, expire_on_commit=False) as db:
            methods = {
                name: AsyncMock(wraps=getattr(db, name))
                for name in ("get", "scalar", "scalars", "commit", "delete", "refresh", "flush")
            }
            yield SimpleNamespace(add=db.add, **methods)

    for module in (
        core,
        accounts_info,
        challenge_settings,
        captcha_settings,
        *vars(screens).values(),
    ):
        if hasattr(module, "SessionFactory"):
            monkeypatch.setattr(module, "SessionFactory", factory)
    monkeypatch.setattr(core, "admin", lambda uid: uid == 7)
    monkeypatch.setattr(screens.settings, "_solver_status", AsyncMock(return_value=""))
    core.reset_history((7, 42))
    yield Panel()
    core.reset_history((7, 42))
    engine.dispose()


@pytest.mark.parametrize(
    "child",
    ["captcha:settings", "challenge:settings", "logs:menu", "joinpolicy:menu", "runtime:menu"],
)
async def test_settings_parent_survives_navigation(panel, child):
    await panel.press("nav:settings", child)
    assert "Настройки" in panel.buttons[NAV_BACK]
    await panel.press(NAV_BACK)
    assert child in panel.buttons
    assert NAV_BACK not in panel.buttons
    await panel.press(NAV_HOME)
    assert panel.keyboard == MAIN


async def test_channel_page_toggle_and_cancel_nested_setting(panel):
    await panel.press(
        "acc:list",
        "acc:view:1",
        "channel:account:1",
        "channel:account:1:1",
        "channel:account:1:2",
        "channel:account:1:3",
        "channel:open:1:-1072",
        "channel:reply:72",
    )
    assert "Выключить" in panel.buttons["channel:reply:72"]
    await panel.press(
        "channel:csettings:72",
        "channel:commentpolicy:open:c:72",
        "channel:commentpolicy:config:c:72",
        "channel:edit:c:72:min_comments",
        NAV_CANCEL,
    )
    assert "channel:edit:c:72:min_comments" in panel.buttons
    assert await panel.state.get_state() is None
    await panel.press(NAV_BACK, NAV_BACK, NAV_BACK)
    assert "Выключить" in panel.buttons["channel:reply:72"]
    await panel.press(NAV_BACK)
    assert "channel:open:1:-1072" in panel.buttons
    await panel.press(NAV_BACK)
    assert "acc:menu:ai:1" in panel.buttons


async def test_editor_preserves_selection_and_returns_to_picker(panel):
    await panel.press(
        "tool:menu",
        "tool:account-settings",
        "tool:account-settings:all",
        "tool:account-settings:continue",
        "tool:account-settings:field:first_name",
        "tool:acctconfirm:field:first_name",
        NAV_CANCEL,
    )
    assert "tool:account-settings:photo" in panel.buttons
    assert (await panel.state.get_data())["management_account_ids"] == [1, 2]
    await panel.press(NAV_BACK)
    assert panel.buttons["tool:account-settings:toggle:2"].startswith("✅")
    await panel.press(NAV_BACK)
    assert "tool:groups" in panel.buttons


async def test_account_choice_toggle_and_cancel(panel):
    await panel.press(
        "acc:list",
        "acc:view:1",
        "acc:menu:ai:1",
        "acc:ai:1",
        "acc:agents:1",
        "acc:setagent:x:1:1",
        "acc:personaoverride:1",
        NAV_CANCEL,
    )
    assert "Demo" in panel.text and "Выключить" in panel.buttons["acc:ai:1"]
    await panel.press(NAV_BACK)
    assert "acc:menu:ai:1" in panel.buttons


@pytest.mark.parametrize("section", ["example", "persona", "agent"])
async def test_deletion_requires_confirmation_and_returns_to_list(panel, section):
    menu, view = f"{section}:menu", f"{section}:view:1"
    await panel.press(menu, view, f"{section}:delete:1")
    assert panel.buttons[view] == "❌ Отмена"
    await panel.press(view, f"{section}:delete:1", f"{section}:deleteconfirm:1")
    assert view not in panel.buttons and NAV_BACK not in panel.buttons


@pytest.mark.parametrize("section", ["groups", "channels"])
async def test_cancel_search_reopens_account_picker(panel, section):
    await panel.press("tool:menu", f"tool:{section}", f"tool:{section}:account:1", NAV_CANCEL)
    assert f"tool:{section}:all" in panel.buttons
    await panel.press(NAV_BACK)
    assert "tool:account-settings" in panel.buttons


async def test_profile_cancel_and_save_go_back_to_single_editor(panel, monkeypatch):
    update = AsyncMock()
    monkeypatch.setattr(screens.profile.telegram_management, "update_profile", update)
    await panel.press(
        "acc:list",
        "acc:view:2",
        "acc:profile:2",
        "acc:editprofile:2",
        "tool:account-settings:field:first_name",
        NAV_CANCEL,
    )
    update.assert_not_awaited()
    await panel.press("tool:account-settings:field:first_name")
    await panel.enter("New")
    update.assert_awaited_once_with(2, first_name="New")
    await panel.press(NAV_BACK)
    assert "Test 2" in panel.text
    await panel.press(NAV_BACK)
    assert "acc:proxysettings:2" in panel.buttons


async def test_runtime_value_validation_and_back(panel):
    await panel.press("nav:settings", "runtime:menu", "runtime:input:dm_reply_probability")
    await panel.enter("101")
    assert list(panel.buttons) == [NAV_CANCEL]
    await panel.enter("42")
    await panel.press("runtime:apply:all:dm_reply_probability:42")
    assert "runtime:applyconfirm:dm_reply_probability:42" in panel.buttons
    await panel.press("runtime:menu")
    assert "42%" in panel.buttons["runtime:input:dm_reply_probability"]
    await panel.press(NAV_BACK)
    assert "logs:menu" in panel.buttons


async def test_zero_agent_override_and_individual_channel_setting(panel):
    await panel.press(
        "acc:list",
        "acc:view:1",
        "acc:menu:ai:1",
        "acc:agents:1",
        "acc:setagent:x:1:1",
        NAV_BACK,
        "channel:account:1",
        "channel:open:1:-1001",
        "channel:csettings:1",
    )
    assert "0% · от агента" in panel.text
    await panel.press("channel:edit:c:1:reply_probability")
    await panel.enter("75")
    await panel.press(NAV_BACK)
    assert "75%" in panel.text
    await panel.press("channel:inherit:1", "channel:csettings:1")
    assert "75%" in panel.text
    await panel.press("channel:inherit:1", "channel:inheritconfirm:1")
    assert "0% · от агента" in panel.text


async def test_cancel_message_preview_drops_pending_body(panel, monkeypatch):
    send = AsyncMock()
    monkeypatch.setattr(screens.account_messages.telegram_management, "send_message_to_chat", send)
    await panel.press("acc:list", "acc:view:1", "acc:sendmessage:1")
    await panel.state.update_data(
        manual_message_target="@example",
        manual_message_peer={"title": "Чат", "kind": "личный чат", "peer_id": 101},
    )
    await panel.state.set_state(core.Flow.manual_message_text)
    await panel.enter("test")
    assert any(data.startswith("acc:sendmessage:confirm:1:") for data in panel.buttons)
    assert (await panel.state.get_data())["manual_message_body"] == "test"
    await panel.press(NAV_CANCEL)
    send.assert_not_awaited()
    assert await panel.state.get_data() == {}
    assert "acc:sendmessage:1" in panel.buttons


async def test_global_switch_confirmation_is_explicit(panel):
    await panel.press("agent:menu", "agent:global", "agent:globalconfirm:1")
    assert "Выключить общий ИИ" in panel.buttons["agent:global"]
    await panel.press("agent:accounts_toggle", "agent:accounts_toggle_confirm:1")
    assert "Выключить ИИ у всех" in panel.buttons["agent:accounts_toggle"]


async def test_example_input_and_deletion_restore_page(panel):
    await panel.press(
        "acc:list",
        "acc:view:1",
        "acc:menu:learn:1",
        "example:account:1",
        "example:account:1:1",
        "example:addacc:1",
        NAV_CANCEL,
    )
    assert "example:view:2" in panel.buttons
    await panel.press("example:view:2", "example:delete:2", "example:deleteconfirm:2")
    assert "example:view:3" in panel.buttons
    assert "example:view:2" not in panel.buttons
    await panel.press(NAV_BACK)
    assert "acc:learnprompt:1" in panel.buttons


async def test_trigger_and_logs_return_to_their_own_menus(panel):
    await panel.press(
        "tool:menu", "trigger:global", "trigger:global:add", "trigger:global:empty", NAV_CANCEL
    )
    assert "trigger:global:all" in panel.buttons
    await panel.press(
        NAV_BACK,
        NAV_BACK,
        NAV_HOME,
        "nav:settings",
        "logs:menu",
        "logs:category:main",
        "logs:add:main",
        NAV_CANCEL,
    )
    assert "logs:add:main" in panel.buttons
    await panel.press(NAV_BACK, NAV_BACK)
    assert "runtime:menu" in panel.buttons
