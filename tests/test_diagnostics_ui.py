"""Exercise the administrator's real aiogram panel with SQLite and a stub Redis client."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.types import CallbackQuery
from redis.exceptions import ConnectionError

from app.bot.core import NAV_BACK, NAV_CANCEL, Flow, router
from app.bot.screens import diagnostics
from app.services import reply_diagnostics, reply_simulator
from app.storage.models import Account, AppSetting, ChatBinding

pytest_plugins = ("tests.test_bot_flows",)
pytestmark = pytest.mark.asyncio


@pytest.fixture
def redis(monkeypatch):
    client = SimpleNamespace(xrevrange=AsyncMock(return_value=[]))

    @asynccontextmanager
    async def open_redis():
        yield client

    monkeypatch.setattr(diagnostics, "_redis", open_redis)
    return client


@pytest.fixture
def simulation(monkeypatch):
    simulate = AsyncMock(return_value="Условия проверены.")
    monkeypatch.setattr(reply_simulator, "simulate", simulate)
    return simulate


async def _chats(count=2):
    async with diagnostics.SessionFactory() as db:
        for i in range(1, count + 1):
            db.add(
                ChatBinding(
                    account_id=1,
                    id=i,
                    chat_id=1000 + i if i % 2 else -1000 - i,
                    title=f"Chat {i:02}",
                    enabled=i % 2 == 0,
                )
            )
        db.add(ChatBinding(account_id=2, id=100, chat_id=-9999, title="Another account"))
        await db.commit()


async def test_journal_refresh_paging_status_and_navigation(panel, redis, monkeypatch):
    async with diagnostics.SessionFactory() as db:
        account = await db.get(Account, 1)
        account.manual_pause = True
        await db.commit()
    journal = AsyncMock(
        side_effect=[
            ("Первое событие", True),
            ("Обновлено", True),
            ("Старое событие", False),
            ("Старое событие", False),
        ]
    )
    monkeypatch.setattr(reply_diagnostics, "journal_page", journal)
    await panel.press("acc:list", "acc:view:1", "diag:journal:1:0")
    assert "на паузе" in panel.text and "Первое событие" in panel.text
    await panel.press("diag:journal:1:0")
    assert "Обновлено" in panel.text
    await panel.press("diag:journal:1:1")
    assert "Старое событие" in panel.text
    assert "diag:journal:1:2" not in panel.buttons
    await panel.press("diag:sim:1", NAV_BACK)
    journal.assert_awaited_with(redis, 1, 1)
    await panel.press(NAV_BACK)
    assert "acc:menu:ai:1" in panel.buttons


async def test_disabled_account_and_redis_outage_do_not_break_panel(panel, redis):
    async with diagnostics.SessionFactory() as db:
        account = await db.get(Account, 1)
        account.enabled = False
        await db.commit()
    redis.xrevrange.side_effect = ConnectionError("internal detail")
    await panel.press("acc:list", "acc:view:1", "diag:journal:1:0")
    assert "аккаунт выключен" in panel.text
    assert "Redis" in panel.text and "internal detail" not in panel.text
    redis.xrevrange.side_effect = None
    await panel.press("diag:journal:1:0")
    assert "UTC" in panel.text and "Redis" not in panel.text
    await panel.press(NAV_BACK)
    assert "diag:sim:1" in panel.buttons


@pytest.mark.parametrize("mode", ["normal", "reply"])
async def test_group_example_is_deleted_and_not_stored(panel, redis, simulation, monkeypatch, mode):
    await _chats()
    deleted = AsyncMock()
    monkeypatch.setattr(diagnostics, "delete_msg", deleted)
    await panel.press("acc:list", "acc:view:1", "diag:sim:1", "diag:chats:1:0")
    assert "Another account" not in str(panel.buttons)
    assert "⚪ ЛС" in panel.buttons["diag:input:1:1:dm"]
    assert "🟢 Группа" in panel.buttons["diag:group:1:2"]
    retry = f"diag:input:1:2:{mode}"
    await panel.press("diag:group:1:2", retry)
    assert "не сохраняет" in panel.text
    assert await panel.state.get_state() == Flow.simulation_text.state
    sample = "Пример входящего сообщения @account"

    async def check_input(db, redis, **kwargs):
        assert await panel.state.get_data() == {}
        assert not db.commit.called
        deleted.assert_awaited_once()
        return "Тестовое решение"

    simulation.side_effect = check_input
    await panel.enter(sample)
    assert "Тестовое решение" in panel.text and sample not in panel.text
    assert simulation.await_args.args[1] is redis
    assert simulation.await_args.kwargs == {
        "aid": 1,
        "kind": "chat",
        "binding_id": 2,
        "incoming": sample,
        "reply_to_me": mode == "reply",
    }
    await panel.press(retry, NAV_CANCEL)
    assert "diag:input:1:2:reply" in panel.buttons
    await panel.press(NAV_BACK)
    assert "diag:group:1:2" in panel.buttons


async def test_direct_message_paging_cancel_and_text_limits(panel, redis, simulation):
    await _chats(12)
    await panel.press(
        "acc:list",
        "acc:view:1",
        "diag:sim:1",
        "diag:chats:1:0",
        "diag:chats:1:1",
        "diag:input:1:11:dm",
        NAV_CANCEL,
    )
    assert "diag:input:1:11:dm" in panel.buttons
    await panel.press("diag:input:1:11:dm")
    for bad in ("   ", "a" * 4097):
        await panel.enter(bad)
        assert "4096" in panel.text
        assert await panel.state.get_state() == Flow.simulation_text.state
        simulation.assert_not_awaited()
    await panel.enter("x" * 4096)
    assert simulation.await_args.kwargs == {
        "aid": 1,
        "kind": "chat",
        "binding_id": 11,
        "incoming": "x" * 4096,
        "reply_to_me": False,
    }
    await panel.press(NAV_BACK, NAV_BACK)
    assert "diag:channels:1:0" in panel.buttons


async def test_real_private_simulation_does_not_repeat_input_or_configured_reply(panel, redis):
    async with diagnostics.SessionFactory() as db:
        db.add(AppSetting(key="autoresponder.2.enabled", value="true"))
        db.add(AppSetting(key="autoresponder.2.response", value="Текст из настроек"))
        await db.commit()
    await panel.press("acc:list", "acc:view:2", "diag:sim:2", "diag:input:2:0:private")
    await panel.enter("Тестовое сообщение")
    assert "автоответчик" in panel.text
    assert "Тестовое сообщение" not in panel.text and "Текст из настроек" not in panel.text
    assert await panel.state.get_data() == {}
    redis.xrevrange.assert_not_awaited()


async def test_unbound_private_message_and_redacted_simulation_failure(panel, redis, simulation):
    await panel.press("acc:list", "acc:view:2", "diag:sim:2", "diag:chats:2:0")
    assert "диалогов пока нет" in panel.text
    await panel.press("diag:input:2:0:private")
    simulation.side_effect = ConnectionError("sensitive text")
    await panel.enter("sensitive text")
    assert "Redis" in panel.text and "sensitive text" not in panel.text
    assert simulation.await_args.kwargs["kind"] == "private"
    assert simulation.await_args.kwargs["binding_id"] == 0
    assert await panel.state.get_data() == {}


async def test_channel_binding_id_used_without_input_and_oversized_result_bounded(
    panel, redis, simulation
):
    simulation.return_value = "Длинный результат" * 500
    await panel.press(
        "acc:list",
        "acc:view:1",
        "diag:sim:1",
        "diag:channels:1:0",
        "diag:channels:1:1",
        "diag:post:1:11",
    )
    assert simulation.await_args.kwargs == {
        "aid": 1,
        "kind": "channel",
        "binding_id": 11,
        "incoming": "",
        "reply_to_me": False,
    }
    assert await panel.state.get_state() is None
    assert len(panel.text) <= 4096
    await panel.press("diag:post:1:11", NAV_BACK)
    assert "diag:post:1:11" in panel.buttons
    await panel.press(NAV_BACK)
    assert "diag:channels:1:0" in panel.buttons


@pytest.mark.parametrize(
    "route",
    ["diag:input:1:100:normal", "diag:input:1:2:dm", "diag:input:1:0:reply", "diag:group:1:100"],
)
async def test_foreign_or_invalid_chat_cannot_start_input(panel, route):
    await _chats()
    query = CallbackQuery(
        id="button", from_user=panel.user, chat_instance="test", message=panel.message, data=route
    ).as_(panel)
    await router.callback_query.trigger(query, state=panel.state)
    assert await panel.state.get_state() is None
    assert await panel.state.get_data() == {}
    assert "Another account" not in panel.text


@pytest.mark.parametrize("chat_type,user_id", [("supergroup", 7), ("private", 2)])
async def test_diagnostics_require_private_admin(panel, monkeypatch, chat_type, user_id):
    factory = Mock(side_effect=AssertionError("Must not query account data"))
    monkeypatch.setattr(diagnostics, "SessionFactory", factory)
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=user_id),
        chat=SimpleNamespace(type=chat_type),
        answer=AsyncMock(),
    )
    callback = SimpleNamespace(message=message, from_user=message.from_user, answer=AsyncMock())
    for handler in (
        diagnostics.simulator,
        diagnostics.journal,
        diagnostics.targets,
        diagnostics.group_mode,
        diagnostics.simulate_post,
    ):
        await handler(callback)
    await diagnostics.prompt(callback, panel.state)
    await diagnostics.simulate_text(message, panel.state)
    factory.assert_not_called()
    assert callback.answer.await_count == 6
