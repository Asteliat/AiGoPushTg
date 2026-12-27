"""The journal follows real outcomes without copying messages or changing delivery."""

from unittest.mock import AsyncMock, Mock

import pytest

from app.ai.provider import NoReplyNeeded
from app.services.reply_diagnostics import (
    KEEP_SECONDS,
    MAX_EVENTS,
    PAGE_SIZE,
    DecisionTrace,
    journal_page,
    record_decision,
)
from app.workers import redis_keys, state
from tests.fakes import FakeRedis
from tests.test_worker_pipeline import Env
from tests.test_worker_triggers import make_rule


@pytest.fixture
def notify(monkeypatch):
    sender = AsyncMock(return_value=True)
    monkeypatch.setattr(state, "enqueue_notification", sender)
    return sender


def outcome(env):
    [(event_id, fields)] = env.redis.streams[redis_keys.reply_decisions(1)]
    assert event_id
    return fields


@pytest.mark.parametrize(
    "reason",
    [
        "disabled",
        "paused",
        "ai_disabled",
        "global_off",
        "learning",
        "no_agent",
        "agent_off",
        "manual_route",
        "chat_off",
        "invalid_mode",
    ],
)
async def test_early_gate_records_explanation_without_generating(reason, notify):
    env = Env()
    if reason == "global_off":
        env.factory.objects["AppSetting", "ai_global_enabled"].value = "false"
    elif reason == "chat_off":
        env.factory.scalars_by_entity["ChatBinding"].enabled = False
    elif reason == "agent_off":
        env.factory.objects["AIAgent", 2].enabled = False
    elif reason == "manual_route":
        env.account.reply_mode = "manual"
        env.factory.objects.pop(("AppSetting", "log_chat_ids_replies"))
    else:
        field, value = {
            "disabled": ("enabled", False),
            "paused": ("manual_pause", True),
            "ai_disabled": ("ai_enabled", False),
            "no_agent": ("ai_agent_id", None),
            "learning": ("learning_status", "training"),
            "invalid_mode": ("reply_mode", "other"),
        }[reason]
        setattr(env.account, field, value)
    await env.run()
    assert outcome(env)["reason"] == reason
    assert not env.generated and not env.event.replies
    notify.assert_not_awaited()


async def test_unrelated_groups_and_outgoing_messages_do_not_fill_the_journal():
    env = Env(labels={})
    await env.run()
    env.labels[env.event.chat_id] = "group"
    env.event.message.out = True
    await env.run()
    assert not env.redis.streams


@pytest.mark.parametrize(
    "mode,queued,expected",
    [
        ("manual", True, "prepared"),
        ("manual", False, "queue_error"),
        ("automatic", False, "sent"),
    ],
)
async def test_journal_distinguishes_draft_queue_and_delivery(mode, queued, expected, notify):
    env = Env(reply_mode=mode, text="@account1 private-input")
    notify.return_value = queued
    await env.run()
    entry = outcome(env)
    assert entry == {"chat": "-100", "msg": "10", "route": "mention", "reason": expected}
    raw = repr(env.redis.streams)
    assert all(value not in raw for value in ("private-input", "Ответ ИИ", "Чат 1", "account1"))
    assert bool(env.event.replies) == (expected == "sent")


async def test_real_roll_and_cooldown_are_reported(monkeypatch):
    monkeypatch.setattr("app.workers.reply_pipeline.random.randint", lambda a, b: 55)
    env = Env(mention_probability="54")
    await env.run()
    assert outcome(env)["roll"] == "55"
    assert outcome(env)["reason"] == "probability"
    page, more = await journal_page(env.redis, 1)
    assert "54%" in page and "55 из 100" in page and not more

    env = Env()
    env.account.reply_cooldown_seconds_override = 100
    await env.redis.set(redis_keys.reply_cooldown(1, -100), "1", ex=37)
    await env.run()
    assert outcome(env)["reason"] == "cooldown" and outcome(env)["wait"] == "37"
    assert not env.generated


async def test_trigger_only_records_numeric_rule_id(notify):
    env = Env(text="unique-trigger")
    env.factory.scalar_rows = [make_rule(terms="unique-trigger")]
    await env.run()
    assert outcome(env) == {
        "route": "trigger",
        "rule_id": "11",
        "chat": "-100",
        "msg": "10",
        "reason": "sent",
    }
    assert "unique-trigger" not in repr(env.redis.streams)


async def test_late_settings_change_and_model_decline_are_distinct(notify):
    env = Env()

    async def cancel(db, **kwargs):
        env.account.manual_pause = True
        return await env.generate(db, **kwargs)

    await env.run(generate=cancel)
    assert outcome(env)["reason"] == "changed" and not env.event.replies
    env = Env(text="unaddressed", proactive_probability="100")
    await env.run(generate=AsyncMock(side_effect=NoReplyNeeded()))
    assert outcome(env)["reason"] == "declined"


async def test_redis_journal_outage_does_not_change_send_or_log_input(notify, caplog):
    env = Env(text="secret-body @account1")
    env.redis.pipeline = Mock(side_effect=RuntimeError("secret-exception"))
    await env.run()
    assert env.event.replies == ["Ответ ИИ"]
    assert "secret-exception" not in caplog.text and "secret-body" not in caplog.text


async def test_stream_is_bounded_filtered_paginated_and_account_scoped():
    redis = FakeRedis()
    key = redis_keys.reply_decisions(1)
    for i in range(1, MAX_EVENTS + 2):
        await record_decision(redis, 1, -100, i, DecisionTrace("sent"))
    await record_decision(redis, 1, -100, 999, DecisionTrace("arbitrary-text"))
    await record_decision(redis, 2, -200, 101, DecisionTrace("changed"))
    assert len(redis.streams[key]) == MAX_EVENTS and redis.expires[key] == KEEP_SECONDS
    assert redis.streams[key][-1][1]["msg"] == "2"
    assert "arbitrary-text" not in repr(redis.streams)
    page, more = await journal_page(redis, 1)
    assert more and page.count("✅") == PAGE_SIZE and "-200" not in page
    assert "сообщение #101" in page
    assert "сообщение #101" not in (await journal_page(redis, 1, 1))[0]
    assert not (await journal_page(redis, 1, MAX_EVENTS // PAGE_SIZE))[1]
    assert not (await journal_page(redis, 3))[1]


async def test_stale_and_malformed_events_are_never_shown():
    redis = FakeRedis()
    key = redis_keys.reply_decisions(1)
    await record_decision(redis, 1, -100, 1, DecisionTrace("sent"))
    latest, valid = redis.streams[key][0]
    redis.streams[key] = [
        ("1000000000000-0", valid),
        (latest, dict(valid, msg="secret")),
        (latest, dict(valid, reason="secret")),
    ]
    text, more = await journal_page(redis, 1)
    assert "Решений пока нет" in text and "secret" not in text and not more
