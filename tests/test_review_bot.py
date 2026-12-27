"""Exercise login and confirmation against local SQLite and Telegram stand-ins."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import CallbackQuery
from telethon.errors import SessionPasswordNeededError

from app.bot.core import Flow, router
from app.bot.screens import account_messages, login, start
from app.storage.models import Account
from app.telegram_gateway import enroll
from tests.test_bot_flows import Panel

pytest_plugins = ("tests.test_bot_flows",)
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "enabled,paused,status,description",
    [
        (True, True, "paused", "на паузе"),
        (False, False, "disconnected", "аккаунт выключен"),
        (True, False, "connecting", "аккаунт включён"),
    ],
)
async def test_relogin_keeps_operator_settings(
    panel, monkeypatch, enabled, paused, status, description
):
    """Replacing credentials must not resume a paused or disabled account."""
    monkeypatch.setattr(enroll, "SessionFactory", login.SessionFactory)
    async with login.SessionFactory() as db:
        account = await db.get(Account, 1)
        account.ai_enabled = True
        account.reply_mode = "automatic"
        account.ai_agent_id = 1
        account.manual_pause = paused
        account.enabled = enabled
        account.proxy_config_encrypted = "existing-proxy"
        await db.commit()

    user = SimpleNamespace(id=1, first_name="Test", last_name="", username="test")
    updated = await enroll.save_authorized_account(user, "fresh_session", None)
    text = enroll.enrollment_summary(updated)
    assert description in text
    assert "ИИ аккаунта включён" in text
    assert "автоматический" in text
    async with login.SessionFactory() as db:
        saved = await db.get(Account, 1)
        assert saved.manual_pause is paused
        assert saved.enabled is enabled
        assert saved.ai_enabled and saved.reply_mode == "automatic"
        assert saved.connection_status == status
        assert saved.session_path == "fresh_session"
        assert saved.proxy_config_encrypted == "existing-proxy"


async def test_terminal_and_qr_save_same_account_with_safe_defaults(panel, monkeypatch, tmp_path):
    cfg = SimpleNamespace(data_dir=tmp_path, telegram_api_id=1, telegram_api_hash="test")
    monkeypatch.setattr(enroll, "get_settings", lambda: cfg)
    monkeypatch.setattr(enroll, "SessionFactory", login.SessionFactory)
    monkeypatch.setattr("builtins.input", lambda _: "+123456789")
    user = SimpleNamespace(id=123, first_name="Test", last_name="", username="test")
    qr = SimpleNamespace(wait=AsyncMock(), url="tg://login?token=test")
    client = SimpleNamespace(
        start=AsyncMock(),
        connect=AsyncMock(),
        get_me=AsyncMock(return_value=user),
        disconnect=AsyncMock(),
        qr_login=AsyncMock(return_value=qr),
    )

    def make_client(path, *_args, **_kwargs):
        from pathlib import Path

        Path(path).with_suffix(".session").touch()
        return client

    monkeypatch.setattr(enroll, "TelegramClient", make_client)
    await enroll.main()
    client.start.assert_awaited_once_with(phone="+123456789")
    async with login.SessionFactory() as db:
        new_account = await db.get(Account, 3)
        assert new_account.enabled and not new_account.ai_enabled
        assert new_account.reply_mode == "manual"
        assert "123456789" not in new_account.session_path
        new_account.manual_pause = True
        await db.commit()

    bot = SimpleNamespace(
        send_photo=AsyncMock(return_value=SimpleNamespace(message_id=5)),
        delete_message=AsyncMock(),
        send_message=AsyncMock(),
    )
    await login.qr_login(bot, panel.user.id)
    assert "на паузе" in bot.send_message.await_args.args[1]
    bot.delete_message.assert_awaited_once_with(panel.user.id, 5)
    assert client.disconnect.await_count == 2


async def test_qr_two_factor_closes_client_and_never_prompts_for_a_secret(
    panel, monkeypatch, tmp_path
):
    cfg = SimpleNamespace(data_dir=tmp_path, telegram_api_id=1, telegram_api_hash="test")
    monkeypatch.setattr(enroll, "get_settings", lambda: cfg)
    qr = SimpleNamespace(
        wait=AsyncMock(side_effect=SessionPasswordNeededError(request=None)),
        url="tg://login?token=test",
    )
    client = SimpleNamespace(
        connect=AsyncMock(),
        disconnect=AsyncMock(),
        qr_login=AsyncMock(return_value=qr),
    )

    def make_client(path, *_args, **_kwargs):
        from pathlib import Path

        Path(path).with_suffix(".session").touch()
        return client

    monkeypatch.setattr(enroll, "TelegramClient", make_client)
    bot = SimpleNamespace(
        send_photo=AsyncMock(return_value=SimpleNamespace(message_id=5)),
        delete_message=AsyncMock(),
        send_message=AsyncMock(),
    )
    await login.qr_login(bot, panel.user.id)
    bot.delete_message.assert_awaited_once_with(panel.user.id, 5)
    client.disconnect.assert_awaited_once()
    assert not list((tmp_path / "sessions").iterdir())
    assert login.TERMINAL_INSTRUCTIONS in bot.send_message.await_args.args[1]


@pytest.mark.parametrize(
    "route", ["acc:add:terminal", "acc:add:phone:direct", "acc:add:phone:proxy"]
)
async def test_terminal_and_legacy_phone_buttons_are_read_only(panel, route):
    query = CallbackQuery(
        id="button", from_user=panel.user, chat_instance="test", message=panel.message, data=route
    ).as_(panel)
    await router.callback_query.trigger(query, state=panel.state)
    assert "python -m app.telegram_gateway.enroll" in panel.text
    assert await panel.state.get_state() is None


async def test_admin_cannot_render_panel_in_group(panel, monkeypatch):
    chat = SimpleNamespace(id=-100, type="supergroup")
    message = SimpleNamespace(from_user=panel.user, chat=chat, answer=AsyncMock())
    await start.start(message, panel.state)
    message.answer.assert_not_awaited()
    callback = SimpleNamespace(from_user=panel.user, message=message, answer=AsyncMock())
    render = AsyncMock()
    monkeypatch.setattr(start, "edit", render)
    await start.home_cb(callback, panel.state)
    render.assert_not_awaited()
    callback.answer.assert_awaited_once()


async def _preview(panel, target, body):
    await panel.press("acc:list", "acc:view:1", "acc:sendmessage:1")
    await panel.enter(target)
    await panel.enter(body)
    return next(data for data, label in panel.buttons.items() if "Отправить сейчас" in label)


async def test_old_preview_cannot_confirm_new_draft(panel, monkeypatch):
    """Два сообщения /start в одной личке разделяют состояние одного пользователя."""
    second = Panel()
    second.state = panel.state
    second.message = second.message.model_copy(update={"message_id": 50})
    gateway = account_messages.telegram_management
    preview = AsyncMock(
        side_effect=[
            {"title": "Первый", "kind": "личный чат", "peer_id": 101},
            {"title": "Второй", "kind": "личный чат", "peer_id": 202},
        ]
    )
    send = AsyncMock(return_value={"title": "Второй", "message_id": 1})
    monkeypatch.setattr(gateway, "preview_message_target", preview)
    monkeypatch.setattr(gateway, "send_message_to_chat", send)
    old_button = await _preview(panel, "@first", "Текст А")
    new_button = await _preview(second, "@second", "Текст Б")

    # Устаревшей кнопке достаточно ответить всплывающим уведомлением.
    # Panel.press требовал бы ещё и перерисовать экран.
    stale = CallbackQuery(
        id="stale",
        from_user=panel.user,
        chat_instance="test",
        message=panel.message,
        data=old_button,
    ).as_(panel)
    await router.callback_query.trigger(stale, state=panel.state)
    assert send.await_count == 0, (
        f"Кнопка под «Текст А» вызвала отправку другого черновика — {send.await_args}"
    )

    await second.press(new_button)
    assert send.await_count == 1, "Устаревшая кнопка помешала подтвердить новый черновик"


async def test_duplicate_click_or_different_panel_never_reuses_a_draft(panel, monkeypatch):
    gateway = account_messages.telegram_management
    preview = AsyncMock(return_value={"title": "Чат", "kind": "личный чат", "peer_id": 101})
    send = AsyncMock(return_value={"title": "Чат", "message_id": 1})
    monkeypatch.setattr(gateway, "preview_message_target", preview)
    monkeypatch.setattr(gateway, "send_message_to_chat", send)
    body = "Текст <без форматирования> & символы"
    button = await _preview(panel, "@first", body)
    assert body in panel.text

    async def click(message, data=button):
        query = CallbackQuery(
            id="press", from_user=panel.user, chat_instance="test", message=message, data=data
        ).as_(panel)
        await router.callback_query.trigger(query, state=panel.state)

    await click(panel.message.model_copy(update={"message_id": 99}))
    await click(panel.message, "acc:sendmessage:confirm:1")
    send.assert_not_awaited()
    await asyncio.gather(click(panel.message), click(panel.message))
    send.assert_awaited_once_with(1, "@first", body, expected_peer_id=101)
    assert await panel.state.get_data() == {}


@pytest.mark.parametrize("age,allowed", [(899.9, True), (900, False), (901, False), (None, False)])
async def test_manual_confirmation_expires_after_fifteen_minutes(panel, monkeypatch, age, allowed):
    gateway = account_messages.telegram_management
    preview = AsyncMock(return_value={"title": "Чат", "kind": "личный чат", "peer_id": 101})
    send = AsyncMock(return_value={"title": "Чат", "message_id": 1})
    monkeypatch.setattr(gateway, "preview_message_target", preview)
    monkeypatch.setattr(gateway, "send_message_to_chat", send)
    now = 100.0
    monkeypatch.setattr(account_messages, "monotonic", lambda: now)
    button = await _preview(panel, "@first", "Текст")
    if age is None:
        await panel.state.update_data(manual_message_issued_at=None)
    else:
        now += age
    query = CallbackQuery(
        id="confirm", from_user=panel.user, chat_instance="test", message=panel.message, data=button
    ).as_(panel)
    await router.callback_query.trigger(query, state=panel.state)
    assert send.await_count == int(allowed)
    assert await panel.state.get_data() == {}


async def test_maximum_length_manual_message_keeps_complete_text_and_confirm_panel(panel):
    await panel.press("acc:list", "acc:view:1", "acc:sendmessage:1")
    await panel.state.update_data(
        manual_message_target="@example",
        manual_message_peer={"title": "Чат", "kind": "личный чат", "peer_id": 101},
    )
    await panel.state.set_state(Flow.manual_message_text)
    sent = SimpleNamespace(chat=panel.message.chat, message_id=321)
    body = SimpleNamespace(reply=AsyncMock(return_value=sent))
    m = SimpleNamespace(
        from_user=panel.user,
        chat=panel.message.chat,
        text="Б" * 4096,
        answer=AsyncMock(return_value=body),
        delete=AsyncMock(),
    )
    await account_messages.manual_message_text_received(m, panel.state)
    m.delete.assert_awaited_once()
    m.answer.assert_awaited_once_with(m.text)
    assert len(body.reply.await_args.args[0]) <= 4096
    data = await panel.state.get_data()
    assert data["manual_message_body"] == m.text
    assert data["ui_message_id"] == 321
