"""Exercise the channel preview and actual outcomes without Telegram or a provider."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.ai.provider import AIUnavailableError
from app.workers import channel_monitor, redis_keys
from app.workers.channel_simulation import simulate_channel
from tests.test_channel_post_flow import Harness, analysis_result


def ready_channel():
    h = Harness()
    h.agent.model = "test-model"
    h.agent.base_url = "https://private.example/v1"
    h.agent.api_key = "private-api-key"
    h.account.channel_wait_seconds = 90
    h.account.channel_min_comments = 2
    h.account.channel_insufficient_action = "wait"
    return h


async def preview(h):
    before = h.redis.values.copy(), h.redis.expires.copy()
    text = await simulate_channel(h.factory(), h.redis, h.account, h.binding)
    assert 0 < len(text) <= 1500
    assert "private-api-key" not in text and "private.example" not in text
    assert not h.factory.commits and not h.factory.added
    assert (h.redis.values, h.redis.expires) == before
    assert not h.redis.streams and not h.redis.evals
    return text


@pytest.mark.asyncio
async def test_preview_inherits_agent_over_account_but_honors_channel_zero(monkeypatch):
    h = ready_channel()
    h.account.channel_reply_probability = 85
    h.agent.channel_reply_probability_override = 62
    h.account.channel_reply_cooldown_seconds = 230
    h.agent.channel_reply_cooldown_seconds_override = 80
    await h.redis.set(redis_keys.channel_reply_cooldown(7, 500), "1", ex=37)
    monkeypatch.setattr("random.randint", lambda *_: pytest.fail("preview must not roll"))
    text = await preview(h)
    assert "62% (агент 62% → аккаунт 85%)" in text
    assert "80 с (агент 80 с → аккаунт 230 с)" in text
    assert "Осталось 37 с" in text
    assert "Telegram" in text and "неизвестно" in text

    h.binding.reply_probability_override = 0
    h.binding.reply_cooldown_seconds_override = 0
    text = await preview(h)
    assert "только анализ" in text
    assert "0% (канал 0%" in text and "0 с (канал 0 с" in text
    assert "Осталось 37 с" not in text


@pytest.mark.asyncio
async def test_preview_distinguishes_manual_drafts_busy_and_unknown_redis():
    h = ready_channel()
    h.binding.reply_cooldown_seconds_override = 60
    await h.redis.set(redis_keys.channel_cooldown_lock(7, 500), "owner", ex=17)
    assert "17 с" in await preview(h)
    h.redis.exists = AsyncMock(side_effect=ConnectionError())
    text = await preview(h)
    assert "неизвестно" in text and "Redis" in text and "канал свободен" not in text
    h.redis.exists.reset_mock()
    h.binding.reply_mode_override = "manual"
    text = await preview(h)
    assert "черновиком" in text and "ручной режим (канал)" in text
    h.redis.exists.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action, expected",
    [
        ("wait", "пока не наберётся минимум"),
        ("skip", "пропустит пост"),
        ("skip_empty", "При нуле"),
        ("off_wait", "не ждёт"),
    ],
)
async def test_preview_explains_actual_comment_threshold(action, expected):
    h = ready_channel()
    h.binding.insufficient_action_override = action
    h.binding.comment_wait_seconds_override = 0
    h.binding.min_comments_override = 4
    text = await preview(h)
    assert expected in text
    if not action.startswith("off"):
        assert "комментариев — 4" in text and "через 1 с" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target, field, value, expected",
    [
        ("binding", "enabled", False, "Включите комментарии"),
        ("binding", "reply_enabled", False, "Включите комментарии"),
        ("account", "ai_enabled", False, "Включите ИИ"),
        ("account", "ai_agent_id", None, "Назначьте"),
        ("agent", "enabled", False, "выключен"),
        ("agent", "api_key", " ", "не настроен"),
        ("agent", "model", " ", "модель"),
        ("global", "value", "false", "для всего бота"),
    ],
)
async def test_preview_explains_first_blocker(target, field, value, expected):
    h = ready_channel()
    obj = (
        h.factory.objects[("AppSetting", "ai_global_enabled")]
        if target == "global"
        else getattr(h, target)
    )
    setattr(obj, field, value)
    assert expected in await preview(h)


async def process(h):
    await h.monitor.process_post(SimpleNamespace(id=500), 500, 42, "Private post", "Private name")
    stream = h.redis.streams.get(redis_keys.reply_decisions(7), [])
    return [fields for _, fields in stream]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, mode, reason",
    [
        ("approved", "automatic", "channel_published"),
        ("approved", "manual", "channel_manual"),
        ("skipped_probability", "automatic", "channel_probability"),
        ("skipped_ai", "automatic", "channel_declined"),
        ("needs_review", "automatic", "channel_review"),
        ("legacy", "automatic", "channel_legacy"),
    ],
)
async def test_real_outcome_has_one_record_without_payload(monkeypatch, status, mode, reason):
    h = Harness(publication_status=status, reply_mode=mode)
    h.patch_world(monkeypatch, analysis_result=analysis_result(publication_status=status))
    chance = 0 if status == "skipped_probability" else 100
    h.binding.reply_probability_override = chance
    expected = {"route": "channel", "reason": reason, "chat": "500", "msg": "42"}
    if status != "legacy":
        expected["probability"] = str(chance)
    assert await process(h) == [expected]
    assert len(h.sent_messages) == int(reason == "channel_published")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["locked", "done", "waiting", "unknown"])
async def test_duplicates_and_repeated_polls_do_not_fill_the_journal(monkeypatch, case):
    h = ready_channel()
    h.patch_world(monkeypatch, analysis_result=analysis_result())
    if case == "locked":
        await h.redis.set(redis_keys.channel_post(7, 500, 42), "another-owner")
    elif case == "unknown":
        h.factory.scalars_by_entity["ChannelBinding"] = []
    else:
        h.state.status = case
        h.factory.scalars_by_entity["ChannelPostState"] = h.state
        h.client.comments.clear()
    assert await process(h) == []
    assert not h.sent_messages


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case, reason, wait",
    [
        ("disabled", "channel_disabled", None),
        ("ai", "channel_ai_off", None),
        ("agent", "channel_agent", "300"),
        ("discussion", "channel_discussion", "1800"),
        ("comments", "channel_wait", "90"),
        ("threshold", "channel_threshold", None),
        ("cooldown", "channel_cooldown", "24"),
        ("busy", "channel_busy", "60"),
        ("provider", "channel_ai_error", "300"),
    ],
)
async def test_worker_explains_actual_blocks(monkeypatch, case, reason, wait):
    h = ready_channel()
    h.patch_world(monkeypatch, analysis_result=analysis_result())
    if case == "disabled":
        h.binding.enabled = False
    elif case == "ai":
        h.account.ai_enabled = False
    elif case == "agent":
        h.agent.enabled = False
    elif case == "discussion":
        h.client._handle_request = AsyncMock(return_value=SimpleNamespace(chats=[], messages=[]))
    elif case in {"comments", "threshold"}:
        h.client.comments.clear()
        if case == "threshold":
            h.binding.insufficient_action_override = "skip"
            h.state.status = "waiting"
            h.factory.scalars_by_entity["ChannelPostState"] = h.state
    elif case == "provider":
        failure = AsyncMock(side_effect=AIUnavailableError("sensitive provider text"))
        monkeypatch.setattr(channel_monitor, "analyze_channel_post", failure)
    else:
        h.binding.reply_cooldown_seconds_override = 90
        timer = (
            redis_keys.channel_cooldown_lock
            if case == "busy"
            else redis_keys.channel_reply_cooldown
        )
        await h.redis.set(timer(7, 500), "owner", ex=24)

    (row,) = await process(h)
    assert row["reason"] == reason and row.get("wait") == wait
    assert "sensitive" not in str(row)
    assert not h.sent_messages


@pytest.mark.asyncio
async def test_journal_failure_after_release_does_not_change_success(monkeypatch):
    h = ready_channel()
    h.patch_world(monkeypatch, analysis_result=analysis_result())
    h.binding.reply_cooldown_seconds_override = 30
    attempts = []

    def failed_pipeline(**kwargs):
        attempts.append(h.redis.values.copy())
        raise ConnectionError()

    h.redis.pipeline = failed_pipeline
    await process(h)
    (remaining,) = attempts
    assert redis_keys.channel_post(7, 500, 42) not in remaining
    assert redis_keys.channel_cooldown_lock(7, 500) not in remaining
    assert h.state.status == "done"
    assert len(h.sent_messages) == 1
