"""Проверки смены настроек во время генерации ответа в AiGoPushTg.

Тесты используют двойники из проекта. Сеть и запущенные сервисы не нужны.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telethon.errors import FloodWaitError

from app.ai import provider
from app.services import ai_responses
from app.workers import reply_pipeline, state
from tests.test_worker_pipeline import Env, make_agent
from tests.test_worker_triggers import make_rule


@pytest.fixture
def reply_env(monkeypatch):
    """Доступ к БД и уведомления заменены, проверка перед отправкой остаётся настоящей."""
    env = Env(reply_mode="automatic")
    env.factory.scalars_by_entity["ChatBinding"] = SimpleNamespace(enabled=True)
    monkeypatch.setattr(state, "enqueue_notification", AsyncMock(return_value=True))
    return env


@pytest.mark.asyncio
async def test_manual_draft_stays_unsent_after_switch_to_automatic(reply_env):
    """Включение автоответов не должно публиковать уже начатый ручной черновик."""
    env = reply_env
    env.account.reply_mode = "manual"

    async def switch_mode_during_generation(db, **kwargs):
        draft = await env.generate(db, **kwargs)
        env.account.reply_mode = "automatic"
        return draft

    await env.run(generate=switch_mode_during_generation)

    assert len(env.generated) == 1, "Тест должен дойти до генерации черновика"
    assert env.event.replies == [], "Бот отправил черновик, начатый в ручном режиме"
    assert env.client.sent == [], "Бот отправил ручной черновик отдельным сообщением"


@pytest.mark.asyncio
async def test_draft_is_not_sent_after_agent_change(reply_env):
    """После смены агента старый ответ нельзя отправлять от имени нового агента."""
    env = reply_env
    new_agent = make_agent()
    new_agent.id = 3
    env.factory.objects[("AIAgent", new_agent.id)] = new_agent

    async def switch_agent_during_generation(db, **kwargs):
        draft = await env.generate(db, **kwargs)
        env.account.ai_agent_id = new_agent.id
        return draft

    await env.run(generate=switch_agent_during_generation)

    assert len(env.generated) == 1, "Тест должен дойти до генерации черновика"
    assert env.event.replies == [], "Бот отправил ответ предыдущего агента после смены агента"
    assert env.client.sent == [], "Бот отправил ответ предыдущего агента отдельным сообщением"


@pytest.mark.asyncio
async def test_disabled_chat_is_not_processed_with_stale_labels(reply_env):
    env = reply_env
    env.factory.scalars_by_entity["ChatBinding"].enabled = False
    await env.run()
    assert not env.generated
    assert not env.redis.lists


@pytest.mark.asyncio
async def test_chat_disabled_during_flood_wait_cancels_retry(reply_env, monkeypatch):
    env = reply_env
    attempts = []

    async def flood(text):
        attempts.append(text)
        env.factory.scalars_by_entity["ChatBinding"].enabled = False
        raise FloodWaitError(request=None, capture=1)

    monkeypatch.setattr(reply_pipeline.asyncio, "sleep", AsyncMock())
    env.event.reply = flood
    await env.run()
    assert len(attempts) == 1


@pytest.mark.asyncio
async def test_discussion_switch_is_rechecked_before_send(reply_env):
    env = reply_env
    binding = SimpleNamespace(discussion_group_id=-100, chat_replies_enabled_override=True)
    env.factory.scalars_by_entity["ChannelBinding"] = binding

    async def disable_discussion(db, **kwargs):
        draft = await env.generate(db, **kwargs)
        binding.chat_replies_enabled_override = False
        return draft

    await env.run(allow_unbound=True, channel_id=-200, generate=disable_discussion)
    assert len(env.generated) == 1
    assert not env.event.replies


@pytest.mark.asyncio
async def test_trigger_never_reads_or_forwards_chat_history(reply_env, monkeypatch):
    env = reply_env
    rules = [make_rule(terms="привет")]
    env.factory.scalar_queue = [rules, rules, [], rules]  # Third query loads style examples.
    env.client.iter_messages = Mock(side_effect=AssertionError("history read"))
    env.account.learning_prompt = "previous messages"
    memory = AsyncMock()
    monkeypatch.setattr(reply_pipeline, "read_conversation_context", memory)
    agent = env.factory.objects["AIAgent", 2]
    agent.model, agent.api_key, agent.base_url = "test", "example", "https://test.invalid"
    monkeypatch.setattr(provider, "AsyncOpenAI", Mock(return_value=AsyncMock()))

    async def completion(client, **kwargs):
        assert env.factory.commits >= 2  # Trigger reservation and read transaction.
        system, user = kwargs["messages"]
        assert "previous messages" not in system["content"]
        assert user["content"] == "Текущее сообщение:\n" + env.event.message.message
        message = SimpleNamespace(content="Готово")
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    monkeypatch.setattr(provider, "chat_completion_with_retry", completion)
    await env.run(generate=ai_responses.generate_response)
    assert env.event.replies == ["Готово"]
    memory.assert_not_awaited()
    env.client.iter_messages.assert_not_called()
