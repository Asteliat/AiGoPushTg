"""Проверки публикации, восстановления постов и согласия на обработку истории."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.bot.screens import channels
from app.settings import get_settings
from app.workers import channel_monitor, redis_keys
from tests.fakes import FakeMessage
from tests.test_channel_post_flow import Harness, analysis_result


def prepare_harness(monkeypatch, *, status: str, mode: str) -> Harness:
    harness = Harness(publication_status=status, reply_mode=mode)
    # Модель и последующее чтение из базы должны возвращать одну запись анализа.
    for field, value in vars(analysis_result(publication_status=status)).items():
        setattr(harness.analysis, field, value)
    harness.factory.scalars_by_entity["ChannelBinding"] = harness.binding
    harness.factory.scalars_by_entity["ChannelAnalysis"] = harness.analysis
    harness.patch_world(monkeypatch, analysis_result=harness.analysis)
    return harness


async def process_test_post(harness: Harness) -> None:
    await harness.monitor.process_post(
        SimpleNamespace(id=500),
        channel_id=500,
        post_id=42,
        post_text="Текст публикации",
        channel_title="Тестовый канал",
    )


@pytest.mark.asyncio
async def test_manual_mode_blocks_new_send_on_publishing_retry(monkeypatch) -> None:
    """После сбоя отправки оператор включил черновики. Ищем старый ответ без новой отправки."""
    # Сохранённый анализ есть, а подтверждения от Telegram и исходящего комментария нет.
    harness = prepare_harness(monkeypatch, status="publishing", mode="manual")
    harness.state.status = "retry"
    harness.factory.scalars_by_entity["ChannelPostState"] = [harness.state, harness.state, "done"]

    await process_test_post(harness)

    assert not harness.sent_messages, "Повторная обработка отправила комментарий в ручном режиме"
    assert harness.analysis.publication_status == "needs_review"


@pytest.mark.asyncio
async def test_pause_during_generation_prevents_publication(monkeypatch) -> None:
    """Пауза, включённая во время запроса к модели, должна остановить отправку."""
    harness = prepare_harness(monkeypatch, status="pending", mode="automatic")

    async def pause_before_returning_analysis(*args, **kwargs):
        harness.account.manual_pause = True
        return harness.analysis

    monkeypatch.setattr(channel_monitor, "analyze_channel_post", pause_before_returning_analysis)

    await process_test_post(harness)

    assert harness.account.manual_pause, "Тест должен дойти до вызова модели"
    assert not harness.sent_messages, "Воркер отправил комментарий после включения паузы"


@pytest.mark.asyncio
async def test_early_retry_releases_post_lock(monkeypatch) -> None:
    """Повторное событие до срока retry не должно блокировать запланированную попытку."""
    harness = Harness()
    harness.patch_world(monkeypatch, analysis_result=analysis_result())
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(channel_monitor, "_utcnow", lambda: now)
    harness.state.status = "retry"
    harness.state.next_retry_at = now + timedelta(seconds=30)
    harness.factory.scalars_by_entity["ChannelPostState"] = [harness.state, "retry"]

    await process_test_post(harness)

    assert not harness.sent_messages, "До наступления срока retry отправлять рано"
    key = redis_keys.channel_post(7, 500, 42)
    ttl = await harness.redis.ttl(key)
    # В FakeRedis запись expires остаётся и после delete. Проверяем наличие ключа.
    assert not await harness.redis.exists(key), (
        f"До повтора осталось 30 с, но воркер оставил блокировку на {ttl} с"
    )


def prepare_learning(monkeypatch):
    harness = Harness()
    monkeypatch.setattr(get_settings(), "history_learning_enabled", True)
    monkeypatch.setattr(channels, "SessionFactory", harness.factory)
    monkeypatch.setattr(channel_monitor, "SessionFactory", harness.factory)
    harness.agent.model = "demo-model"
    harness.agent.base_url = "https://provider.example/v1"
    harness.binding.learning_status = "training"
    harness.binding.learning_agent_id = harness.agent.id
    harness.binding.learning_agent_url = harness.agent.base_url
    harness.binding.learning_started_at = datetime.now(UTC)
    harness.factory.objects[("ChannelBinding", harness.binding.id)] = harness.binding
    return harness


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", ["global", "account", "history", "provider", "consent"])
async def test_disabled_ai_blocks_queued_channel_learning(monkeypatch, disabled):
    """Выключение ИИ должно остановить ещё не начатую передачу истории канала."""
    harness = prepare_learning(monkeypatch)
    if disabled == "global":
        harness.factory.objects[("AppSetting", "ai_global_enabled")].value = "false"
    elif disabled == "history":
        monkeypatch.setattr(get_settings(), "history_learning_enabled", False)
    elif disabled == "provider":
        harness.agent.base_url = "https://different.example/"
    elif disabled == "consent":
        harness.binding.learning_agent_id = None
    else:
        harness.account.ai_enabled = False
    collect = AsyncMock(return_value="Сводка")
    monkeypatch.setattr(channel_monitor, "learn_channel_style", collect)

    await harness.monitor.process_channel_learning(harness.binding.id)

    assert collect.await_count == 0, f"При выключенном ИИ ({disabled}) начат сбор для сводки"
    assert harness.binding.learning_status == "error"
    assert harness.binding.learning_agent_url is None


@pytest.mark.asyncio
async def test_confirmed_learning_binds_provider_and_clears_consent(monkeypatch):
    harness = prepare_learning(monkeypatch)
    harness.binding.learning_status = "idle"
    harness.binding.learning_started_at = None
    harness.binding.learning_agent_id = harness.binding.learning_agent_url = None
    callback = SimpleNamespace(
        data="channel:learn:11",
        message=SimpleNamespace(chat=SimpleNamespace(type="private")),
        answer=AsyncMock(),
    )
    monkeypatch.setattr(channels, "check_cb", AsyncMock(return_value=True))
    screen = AsyncMock()
    monkeypatch.setattr(channels, "edit", screen)
    monkeypatch.setattr(channels, "channel_settings_screen", AsyncMock())
    collect = AsyncMock(return_value="Сводка")
    monkeypatch.setattr(channel_monitor, "learn_channel_style", collect)

    await channels.channel_learn(callback)
    assert harness.binding.learning_status == "idle"
    assert "provider.example" in screen.await_args.args[1]
    callback.data = screen.await_args.args[2].inline_keyboard[0][0].callback_data
    assert callback.data.startswith("channel:learnconfirm:")
    harness.agent.base_url = "https://unexpected.example"
    await channels.channel_learn(callback)
    assert harness.binding.learning_status == "idle"
    harness.agent.base_url = "https://provider.example/v1"
    await channels.channel_learn(callback)
    assert harness.binding.learning_status == "training"
    assert harness.binding.learning_agent_id == harness.agent.id
    assert harness.binding.learning_agent_url == harness.agent.base_url

    await harness.monitor.process_channel_learning(harness.binding.id)
    collect.assert_awaited_once()
    assert harness.binding.learning_prompt == "Сводка"
    assert harness.binding.learning_status == "idle"
    assert harness.binding.learning_agent_url is None
    assert harness.binding.learning_agent_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("found", [True, False])
async def test_ambiguous_send_never_posts_twice_in_auto_mode(monkeypatch, found):
    harness = prepare_harness(monkeypatch, status="publishing", mode="automatic")
    if found:
        harness.client.comments.append(FakeMessage(
            harness.analysis.suggested_response, message_id=987,
            out=True, sender_id=harness.account.telegram_user_id,
        ))
    await process_test_post(harness)
    assert not harness.sent_messages
    assert harness.analysis.publication_status == ("published" if found else "needs_review")
    assert harness.analysis.published_comment_id == (987 if found else None)


@pytest.mark.asyncio
async def test_changed_lock_owner_prevents_send_and_survives_cleanup(monkeypatch):
    harness = prepare_harness(monkeypatch, status="pending", mode="automatic")
    key = redis_keys.channel_post(7, 500, 42)

    async def lose_lock(*args, **kwargs):
        await harness.redis.set(key, "new-owner")
        return harness.analysis

    monkeypatch.setattr(channel_monitor, "analyze_channel_post", lose_lock)
    await process_test_post(harness)
    assert not harness.sent_messages
    assert await harness.redis.get(key) == "new-owner"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "approved"])
@pytest.mark.parametrize("change", ["legacy", "agent", "model", "endpoint", "mode", "unchanged"])
async def test_recovered_draft_requires_the_original_publication_context(monkeypatch, status, change):
    harness = prepare_harness(monkeypatch, status=status, mode="automatic")
    if change == "legacy":
        harness.analysis.publication_context = None
    elif change == "agent":
        harness.account.ai_agent_id = 5
        harness.agent.id = 5
        harness.factory.objects[("AIAgent", 5)] = harness.agent
    elif change == "model":
        harness.agent.model = "another-model"
    elif change == "endpoint":
        harness.agent.base_url = "https://another.example/v1"
    elif change == "mode":
        harness.binding.reply_mode_override = "manual"
    await process_test_post(harness)
    if change == "unchanged":
        assert len(harness.sent_messages) == 1
        assert harness.analysis.publication_status == "published"
    else:
        assert not harness.sent_messages
        assert harness.analysis.publication_status == "needs_review"


@pytest.mark.asyncio
async def test_manual_draft_cannot_be_promoted_on_restart(monkeypatch):
    harness = prepare_harness(monkeypatch, status="pending", mode="manual")
    harness.account.channel_reply_mode = "automatic"
    await process_test_post(harness)
    assert not harness.sent_messages
    assert harness.analysis.publication_status == "needs_review"


@pytest.mark.asyncio
async def test_cooldown_and_post_locks_released_even_if_send_fails(monkeypatch):
    harness = prepare_harness(monkeypatch, status="approved", mode="automatic")
    harness.account.channel_reply_cooldown_seconds = 60
    harness.client.send_message = AsyncMock(side_effect=TimeoutError())
    await process_test_post(harness)
    harness.client.send_message.assert_awaited_once()
    assert not await harness.redis.exists(redis_keys.channel_cooldown_lock(7, 500))
    assert not await harness.redis.exists(redis_keys.channel_post(7, 500, 42))
    assert harness.analysis.publication_status == "publishing"
    assert harness.state.status == "retry"


@pytest.mark.asyncio
async def test_recovery_fetches_due_by_id_and_retires_stale_or_missing(monkeypatch):
    harness = prepare_harness(monkeypatch, status="publishing", mode="automatic")
    now = datetime.now(UTC)
    harness.binding.created_at = now - timedelta(days=10)
    harness.factory.execute_rows = [(i, "retry", now) for i in [1, 42, 43]]
    harness.factory.scalar_queue = [[harness.state], [harness.analysis]]
    harness.client.get_messages = AsyncMock(return_value=[
        FakeMessage("fresh", message_id=1, date=now - timedelta(minutes=5)),
        FakeMessage("expired", message_id=42, date=now - timedelta(hours=5)),
        None,
    ])
    harness.monitor.process_post = AsyncMock()
    await harness.monitor._recover_due(harness.binding, "channel", now)
    await asyncio.gather(*harness.monitor.background_tasks)
    harness.client.get_messages.assert_awaited_once_with("channel", ids=[1, 42, 43])
    assert harness.monitor.process_post.await_args.args[2] == 1
    assert harness.monitor.process_post.await_count == 1
    assert harness.state.status == "done"
    assert harness.analysis.publication_status == "needs_review"


@pytest.mark.asyncio
async def test_recovery_respects_activation_after_sync_and_limits_new_tasks(monkeypatch):
    harness = prepare_harness(monkeypatch, status="approved", mode="automatic")
    now = datetime.now(UTC)
    harness.binding.created_at = now - timedelta(days=1)
    harness.binding.activated_at = now - timedelta(minutes=10)
    harness.client.comments = [
        FakeMessage("fresh", message_id=2, date=now - timedelta(minutes=1)),
        FakeMessage("before activation", message_id=1, date=now - timedelta(minutes=11)),
    ]
    harness.monitor.process_post = AsyncMock()
    await harness.monitor._recover_recent(harness.binding, "channel", now)
    await asyncio.gather(*harness.monitor.background_tasks)
    assert harness.monitor.process_post.await_count == 1
    assert harness.monitor.process_post.await_args.args[2] == 2
    harness.monitor.process_post.reset_mock()
    harness.client.comments = [FakeMessage("burst", message_id=i, date=now) for i in range(50)]
    await harness.monitor._recover_recent(harness.binding, "channel", now)
    await asyncio.gather(*harness.monitor.background_tasks)
    assert harness.monitor.process_post.await_count == channel_monitor.RECOVERY_NEW_BATCH


@pytest.mark.asyncio
async def test_long_scheduled_wait_is_not_treated_as_worker_downtime(monkeypatch):
    harness = prepare_harness(monkeypatch, status="approved", mode="automatic")
    now = datetime.now(UTC)
    harness.binding.activated_at = now - timedelta(days=1)
    harness.factory.execute_rows = [
        (1, "waiting", now - timedelta(seconds=10)),
        (2, "waiting", now - timedelta(hours=2)),
    ]
    harness.client.get_messages = AsyncMock(return_value=[
        FakeMessage("waited", message_id=i, date=now - timedelta(hours=4)) for i in [1, 2]
    ])
    harness.monitor.process_post = AsyncMock()
    await harness.monitor._recover_due(harness.binding, "channel", now)
    await asyncio.gather(*harness.monitor.background_tasks)
    assert harness.monitor.process_post.await_count == 1
    assert harness.monitor.process_post.await_args.args[2] == 1


@pytest.mark.asyncio
async def test_poll_rotates_older_threads_without_reloading_all_of_them(monkeypatch):
    harness = Harness()
    monkeypatch.setattr(channel_monitor, "SessionFactory", harness.factory)
    harness.factory.scalar_rows = [
        SimpleNamespace(post_id=i, discussion_group_id=9, published_comment_id=i)
        for i in range(1, 51)
    ]
    harness.client.entities[9] = SimpleNamespace(id=9)
    polls = []

    async def thread_messages(channel, *, reply_to, limit):
        polls.append(reply_to)
        for item in []:
            yield item

    harness.client.iter_messages = thread_messages
    await harness.monitor.poll_published_comment_replies(harness.binding, "channel")
    first = set(polls)
    assert len(first) == channel_monitor.PUBLISHED_REPLY_POLL_BATCH
    polls.clear()
    await harness.monitor.poll_published_comment_replies(harness.binding, "channel")
    assert first.intersection(polls) == {1}


@pytest.mark.asyncio
async def test_channel_learning_cancel_during_collection_discards_late_result(monkeypatch):
    harness = prepare_learning(monkeypatch)
    harness.binding.learning_prompt = "Прежняя сводка"
    callback = SimpleNamespace(
        data=f"channel:cancellearn:{harness.binding.id}",
        message=SimpleNamespace(chat=SimpleNamespace(type="private")),
        answer=AsyncMock(),
    )
    monkeypatch.setattr(channels, "check_cb", AsyncMock(return_value=True))
    monkeypatch.setattr(channels, "channel_settings_screen", AsyncMock())

    async def collect(*args, **kwargs):
        await channels.cancel_channel_learning(callback)
        return "Не сохранять"

    monkeypatch.setattr(channel_monitor, "learn_channel_style", collect)
    await harness.monitor.process_channel_learning(harness.binding.id)
    assert harness.binding.learning_prompt == "Прежняя сводка"
    assert harness.binding.learning_status == "idle"
    assert harness.binding.learning_started_at is None
    assert harness.binding.learning_agent_id is None
    assert harness.binding.learning_agent_url is None
