from unittest.mock import AsyncMock

import pytest

from app.bot.screens import account_card
from app.storage.models import AIAgent, AppSetting
from tests.fakes import FakeSessionFactory, make_account


@pytest.mark.asyncio
async def test_card_reports_automation_settings_without_exposing_credentials(monkeypatch):
    account = make_account(1, ai_enabled=True, ai_agent_id=2, channel_reply_mode="automatic")
    agent = AIAgent(id=2, name="Test", api_key="private-value", enabled=False)
    factory = FakeSessionFactory({("Account", 1): account, ("AIAgent", 2): agent})
    for key, value in {
        "ai_global_enabled": "false",
        "autoresponder.1.enabled": "true",
        "autoresponder.1.response": "private-response",
    }.items():
        factory.objects["AppSetting", key] = AppSetting(key=key, value=value)
    monkeypatch.setattr(account_card, "SessionFactory", factory)
    monkeypatch.setattr(account_card, "chat_and_channel_counts", AsyncMock(return_value=(2, 1)))
    monkeypatch.setattr(account_card, "neighbour_account_ids", AsyncMock(return_value=(None, None)))
    text, _ = await account_card._account_card(1)
    assert "Общий ИИ выключен" in text
    assert "комментарии по умолчанию автоматически" in text
    assert "Test · выключен · ключ задан" in text
    assert "Черновики доступны в главном меню" in text
    assert "Автоответчик: приостановлен" in text
    assert "private-value" not in text and "private-response" not in text

    agent.api_key = ""
    account.ai_enabled = False
    factory.objects["AppSetting", "log_chat_ids_replies"] = AppSetting(value="17")
    text, _ = await account_card._account_card(1)
    assert "ключ недоступен" in text
    assert "Уведомления о черновиках настроены" in text
    assert "Автоответчик: включён для личных сообщений" in text
